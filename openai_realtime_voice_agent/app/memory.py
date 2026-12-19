"""The second persona's memory: notes she keeps, her diary, a sense of time, and the chat log.

Used with the Home Assistant agent (ha_agent.py), where each conversation ends
after a few minutes of quiet and the next one starts fresh. What carries over:

- Notes. She writes them herself with [remember: ...] in a reply (and removes one
  with [forget: ...]); the tags are taken out before anything is spoken. Only she
  adds notes: the room editor can edit or delete them, not add. Past NOTES_KEPT,
  the oldest move to archive/notes.jsonl (never deleted, but she no longer has them).
- Diary. When a conversation ends, she's asked (in that same conversation, so with
  all of it in mind and in her own voice) for a one- or two-sentence diary entry,
  and for any notes worth keeping; she answers "nothing" to skip a conversation
  that wasn't worth writing about. That reply is never spoken.
- Time. Each new conversation starts with the date and time, and how long it's
  been since she last talked with Espen, with a rule to only bring the gap up
  when it's notable.
- Chat log. Every turn, exactly as it was sent to her and as she answered, for
  checking what speech-to-text made of something. chatlog.jsonl holds the last
  CHATLOG_DAYS days (what the chat log page shows); older days move to one archive
  file per month. Nothing in it is deleted.

context() is what goes in front of the first message of each conversation,
after her body note (avatar_body.avatar_instructions). Only her newest notes and diary
entries are in it; what lasts from all of them is her long-term memory (long_memory.py):
what she knows and their story, which she sorts her notes into each night.

Every night (nightly(), started by main.py) she sorts her new notes and diary
(long_memory.sort), the chat log's old days go to the archive, and her memory files are copied, gzipped, into the add-on's own data
folder. Home Assistant backs that folder up with the add-on, which the media share
isn't unless Media is ticked in a backup.

Files on the media share, next to layout.json:
  memory.json                     {"notes": [...], "diary": [...], "last_talked": "<time>"}
  chatlog.jsonl                   one line per turn, the last CHATLOG_DAYS days
  archive/chatlog-YYYY-MM.jsonl   older turns, by month
  archive/notes.jsonl             notes past NOTES_KEPT, one per line
Copies for the backups: /data/memory-backup/<same names>.gz
"""

from __future__ import annotations

import asyncio
import difflib
import gzip
import json
import logging
import os
import re
import shutil
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

MEMORY_DIR = Path(os.environ.get("AVATAR_MEMORY_DIR", "/media/avatar"))
MEMORY_FILE = MEMORY_DIR / "memory.json"
CHATLOG_FILE = MEMORY_DIR / "chatlog.jsonl"
ARCHIVE_DIR = MEMORY_DIR / "archive"
NOTES_ARCHIVE = ARCHIVE_DIR / "notes.jsonl"
BACKUP_DIR = Path(os.environ.get("AVATAR_MEMORY_BACKUP", "/data/memory-backup"))

NOTES_SHOWN = 60          # newest notes in her context
DIARY_SHOWN = 15          # newest diary entries in her context (however far back they go)
CHATLOG_DAYS = 30         # chat log turns this old move to the archive
NOTES_KEPT = 1000         # oldest notes beyond this move to the archive
NIGHTLY_AT = (3, 30)      # archive + backup copy (before Home Assistant's own backup, ~04:45)
SAME_NOTE = 0.85          # this similar to a note she has → not saved again
NOTE_CHARS = 300

MEMORY_TAG = re.compile(r"\[(remember|forget)\s*:\s*([^\]\n]{1,300})\]\s*", re.I)
UNFINISHED_MEMORY_TAG = re.compile(r"\[(?:remember|forget)\s*:[^\]\n]{0,300}$", re.I)
ANY_TAG = re.compile(r"\[[^\]\n]{0,300}\]\s*")

REMEMBERING = (
    "# Remembering\n"
    "You keep your own memories. When something is worth keeping, add [remember: one short sentence] "
    "anywhere in your reply (it's never spoken): lasting things about Espen and your life together, "
    "what he likes and dislikes, his plans, people and things he mentions, and anything he asks you to "
    "remember. Not small talk, and not what's already in your notes. [forget: a few words of a note] "
    "removes one that's wrong or no longer true."
)
GAP_RULE = (
    "Bring up how long it's been only when it's notable: a long absence, a much shorter one than "
    "usual, or when it connects to something you remember. Usually, just carry on as normal."
)
DIARY_REQUEST = (
    "(Not said by Espen: this conversation is over now. Write a diary entry about it: one or two "
    "sentences in your own voice, about what mattered, as you'd write it for yourself. If nothing "
    "happened that's worth writing down, answer only: nothing. Either way, add [remember: ...] for "
    "anything worth keeping that you haven't noted yet. Don't use any tools or take any actions; this "
    "is never spoken or shown to him.)"
)
# Her answer when a conversation wasn't worth a diary entry.
NOTHING = re.compile(r"^\W*nothing\W*$", re.I)

_zone = None   # Home Assistant's time zone, once ha_agent has looked it up


def set_time_zone(name: str) -> None:
    global _zone
    try:
        from zoneinfo import ZoneInfo
        _zone = ZoneInfo(name)
    except Exception as e:
        logger.warning(f"🧠 unknown time zone {name!r}: {e!r} (using the container's)")


def now() -> datetime:
    return datetime.now(_zone) if _zone else datetime.now().astimezone()


def _parse(stamp: str | None) -> datetime | None:
    try:
        moment = datetime.fromisoformat(stamp or "")
    except ValueError:
        return None
    return moment.astimezone(_zone) if _zone else moment


def part_of_day(moment: datetime) -> str:
    hour = moment.hour
    return ("night" if hour < 5 else "morning" if hour < 12 else "afternoon" if hour < 17
            else "evening" if hour < 23 else "night")


def when(moment: datetime) -> str:
    """"Mon 17 Nov, evening"."""
    return f"{moment:%a} {moment.day} {moment:%b}, {part_of_day(moment)}"


def ago(moment: datetime, at: datetime) -> str:
    seconds = max(0, (at - moment).total_seconds())
    if seconds < 3600:
        minutes = round(seconds / 60)
        return "a minute ago" if minutes <= 1 else f"{minutes} minutes ago"
    if seconds < 86400:
        hours = round(seconds / 3600)
        return "an hour ago" if hours == 1 else f"{hours} hours ago"
    days = round(seconds / 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


# ---------- the file ----------

def _load() -> dict:
    try:
        data = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("notes", [])
    data.setdefault("diary", [])
    return data


def _save(data: dict) -> None:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MEMORY_FILE.with_suffix(".json.part")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(MEMORY_FILE)


def _stamp() -> str:
    return now().isoformat(timespec="minutes")


def _new_id() -> str:
    return uuid.uuid4().hex[:8]


# ---------- notes ----------

def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def remember(text: str) -> bool:
    """Save a note; False if it was empty or she already has one much like it."""
    text = " ".join(text.split())[:NOTE_CHARS].strip()
    if not text:
        return False
    data = _load()
    if any(_similar(text, note.get("text", "")) >= SAME_NOTE for note in data["notes"]):
        return False
    notes = data["notes"] + [{"id": _new_id(), "text": text, "made": _stamp()}]
    if len(notes) > NOTES_KEPT and _archive_notes(notes[:-NOTES_KEPT]):
        notes = notes[-NOTES_KEPT:]
    data["notes"] = notes
    _save(data)
    return True


def _archive_notes(old: list[dict]) -> bool:
    """Her oldest notes, moved out of memory.json; False (they stay where they are) if
    the archive couldn't be written."""
    try:
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        with NOTES_ARCHIVE.open("a", encoding="utf-8") as f:
            for note in old:
                f.write(json.dumps(dict(note, archived=_stamp()), ensure_ascii=False) + "\n")
    except OSError as e:
        logger.warning(f"🧠 couldn't archive old notes, so they stay: {e!r}")
        return False
    logger.info(f"🧠 {len(old)} old note(s) moved to the archive")
    return True


def forget(words: str) -> bool:
    """Remove the note that best matches her words (one containing them, else the closest)."""
    data = _load()
    words = " ".join(words.split()).lower()
    if not words or not data["notes"]:
        return False
    containing = [n for n in data["notes"] if words in n.get("text", "").lower()]
    best = containing[-1] if containing else max(data["notes"], key=lambda n: _similar(words, n.get("text", "")))
    if not containing and _similar(words, best.get("text", "")) < 0.5:
        return False
    data["notes"].remove(best)
    _save(data)
    from app import long_memory   # (it uses this module)
    if long_memory.forget(words):
        logger.info("🧠 forgot a fact in her long-term memory too")
    return True


def handle_tag(kind: str, text: str) -> None:
    """A [remember: ...] or [forget: ...] from her reply. Logged without the words."""
    if kind.lower() == "remember":
        logger.info("🧠 remembered a note" if remember(text) else "🧠 note not saved (already known or empty)")
    else:
        logger.info("🧠 forgot a note" if forget(text) else "🧠 nothing matched to forget")


def take_memory_tags(text: str) -> str:
    """Act on the [remember: ...] / [forget: ...] tags in a reply; the text without them."""
    for tag in MEMORY_TAG.finditer(text):
        handle_tag(tag.group(1), tag.group(2))
    return MEMORY_TAG.sub("", text)


# ---------- time and diary ----------

def touch_talked() -> None:
    """Espen and she just talked (kept in the file, so it survives restarts)."""
    data = _load()
    data["last_talked"] = _stamp()
    _save(data)


def add_diary(reply: str) -> bool:
    """Her answer to the diary request: notes from its tags, the rest as the entry
    (none if she said there was nothing worth writing down)."""
    entry = " ".join(ANY_TAG.sub("", take_memory_tags(reply)).split())
    if not entry or NOTHING.match(entry):
        logger.info("🧠 no diary entry this time")
        return False
    data = _load()
    data["diary"].append({"id": _new_id(), "at": _stamp(), "text": entry})
    _save(data)
    logger.info("🧠 diary entry written")
    return True


def context() -> str:
    """Time, notes, recent diary and how to remember: goes in front of each new conversation."""
    data, at = _load(), now()
    parts = [f"# Time\nNow: {at:%A} {at.day} {at:%B}, {at:%H:%M} ({part_of_day(at)})."]
    last = _parse(data.get("last_talked"))
    if last:
        parts[0] += f"\nLast time you talked with Espen: {ago(last, at)}, {when(last)}.\n{GAP_RULE}"
    from app import long_memory, show_notes   # (they use this module)
    lasting = long_memory.context_part()
    if lasting:
        parts.append(lasting)
    notes = data["notes"][-NOTES_SHOWN:]
    if notes:
        parts.append("# Your newest notes\n" + "\n".join(
            f"- ({_short_date(note.get('made'))}) {note.get('text', '')}" for note in notes))
    recent = [d for d in data["diary"][-DIARY_SHOWN:] if _parse(d.get("at"))]
    if recent:
        parts.append("# Your diary, lately\n" + "\n".join(
            f"- {when(_parse(d['at']))}: {d.get('text', '')}" for d in recent))
    shows = show_notes.context_part()
    if shows:
        parts.append(shows)
    parts.append(REMEMBERING)
    return "\n\n".join(parts)


def _short_date(stamp: str | None) -> str:
    moment = _parse(stamp)
    return f"{moment.day} {moment:%b}" if moment else "?"


# ---------- the room editor ----------

def for_editor() -> dict:
    from app import long_memory   # (it uses this module)
    data = _load()
    return {"notes": data["notes"], "diary": data["diary"], "last_talked": data.get("last_talked"),
            "long": long_memory.for_editor()}


def change_from_editor(sent: dict) -> dict:
    """One change from the editor: {"kind": "notes" or "diary", "id": ..., "text": "new wording"}
    or {"kind": ..., "id": ..., "delete": true} (kinds facts, weeks, months: long_memory's). Only that entry is touched, so an editor
    that has been open a while can't undo what she has written since it was opened.
    Returns her memory as it is now; ValueError (with words for the page) if it can't be done."""
    kind, entry_id = sent.get("kind"), sent.get("id")
    if kind in ("facts", "weeks", "months"):   # her long-term memory
        from app import long_memory
        long_memory.change_from_editor(sent)
        return for_editor()
    if kind not in ("notes", "diary") or not isinstance(entry_id, str):
        raise ValueError("This editor page is out of date: reload it.")
    data = _load()
    entry = next((e for e in data[kind] if e.get("id") == entry_id), None)
    if entry is None:
        raise ValueError("That one isn't there any more.")
    if sent.get("delete") is True:
        data[kind].remove(entry)
    else:
        text = " ".join(str(sent.get("text", "")).split())
        if not text:
            raise ValueError("Empty: use ✕ to delete it.")
        entry["text"] = text
    _save(data)
    return for_editor()


# ---------- chat log ----------

# The nightly archiving rewrites chatlog.jsonl in another thread; turns are appended
# under the same lock so none can land in between and be lost.
_chatlog_lock = threading.Lock()


def log_turn(conversation: str | None, kind: str, heard: str, hidden: str, reply: str) -> None:
    """One turn. kind: "speech" (what speech-to-text heard from Espen), "typed" (what he
    wrote to her on the chat page, chat.py), "unprompted"
    (something she was told to speak up about), "watch" (a moment in a film they watch
    together, watch_mode.py), "diary" (the end-of-conversation request) or "overheard"
    (active mode heard him but didn't ask her; no reply).
    hidden: what was put in front of it, which Espen didn't say."""
    try:
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        line = {"at": _stamp(), "conversation": conversation, "kind": kind,
                "heard": heard, "hidden": hidden, "reply": reply}
        with _chatlog_lock, CHATLOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError as e:
        logger.warning(f"🧠 couldn't write the chat log: {e!r}")


def chatlog() -> list[dict]:
    """The last CHATLOG_DAYS days (older ones are in archive/chatlog-YYYY-MM.jsonl)."""
    try:
        lines = CHATLOG_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    turns = []
    for line in lines:
        try:
            turns.append(json.loads(line))
        except ValueError:
            continue
    return turns


def _archive_old_chatlog() -> int:
    """Move turns older than CHATLOG_DAYS from chatlog.jsonl to one archive file per
    month. The archive is written first and chatlog.jsonl only rewritten after, so a
    crash in between leaves a turn in both places, never in neither (and a line that's
    already in its archive file isn't added again). Returns how many turns moved."""
    cutoff = now() - timedelta(days=CHATLOG_DAYS)
    with _chatlog_lock:
        try:
            lines = CHATLOG_FILE.read_text(encoding="utf-8").splitlines()
        except OSError:
            return 0
        kept, months = [], {}
        for line in lines:
            if not line.strip():
                continue
            try:
                moment = _parse(json.loads(line).get("at"))
            except (ValueError, AttributeError):
                moment = None
            if moment and moment >= cutoff:
                kept.append(line)
            else:   # old, or not readable: archived as it is
                months.setdefault(f"{moment:%Y-%m}" if moment else "undated", []).append(line)
        if not months:
            return 0
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        for month, old in months.items():
            path = ARCHIVE_DIR / f"chatlog-{month}.jsonl"
            try:
                there = set(path.read_text(encoding="utf-8").splitlines())
            except OSError:
                there = set()
            with path.open("a", encoding="utf-8") as f:
                f.writelines(line + "\n" for line in old if line not in there)
        tmp = CHATLOG_FILE.with_suffix(".jsonl.part")
        tmp.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
        tmp.replace(CHATLOG_FILE)
    return sum(len(old) for old in months.values())


# ---------- every night: archive and a copy for the backups ----------

def _copy_for_backups() -> int:
    """Gzipped copies of her memory files (the .json/.jsonl files on the media share,
    and the archive) in the add-on's data folder, which Home Assistant's backups
    include. Only files changed since their last copy are copied. Returns how many."""
    sources = [*MEMORY_DIR.glob("*.json"), *MEMORY_DIR.glob("*.jsonl"),
               *ARCHIVE_DIR.glob("*.jsonl")]
    copied = 0
    for src in sources:
        dest = BACKUP_DIR / src.relative_to(MEMORY_DIR).with_name(src.name + ".gz")
        try:
            if dest.exists() and dest.stat().st_mtime >= src.stat().st_mtime:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_name(dest.name + ".part")
            with src.open("rb") as f, gzip.open(part, "wb") as out:
                shutil.copyfileobj(f, out)
            part.replace(dest)
            copied += 1
        except OSError as e:
            logger.warning(f"🧠 couldn't copy {src.name} for the backups: {e!r}")
    return copied


def housekeeping() -> None:
    """Old chat log days to the archive, then the backup copies. Runs in a thread."""
    moved = _archive_old_chatlog()
    copied = _copy_for_backups()
    logger.info(f"🧠 nightly: {moved} chat log turn(s) moved to the archive, "
                f"{copied} memory file(s) copied for the backups")


def _seconds_until(hour: int, minute: int) -> float:
    at = now()
    then = at.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if then <= at:
        then += timedelta(days=1)
    return (then - at).total_seconds()


async def nightly() -> None:
    """For as long as the add-on runs: housekeeping() a minute after it starts (so a
    fresh copy exists right away), then every night at NIGHTLY_AT: she sorts what's new
    into her long-term memory (long_memory.sort, once she has started one), then
    housekeeping(), so the copy has it."""
    from app import long_memory   # (it uses this module)
    await asyncio.sleep(60)
    night = False
    while True:
        if night and long_memory.started():
            try:
                await long_memory.sort("nightly")
            except Exception:
                logger.exception("🧠🌙 nightly sorting failed")
        try:
            await asyncio.to_thread(housekeeping)
        except Exception:
            logger.exception("🧠 nightly memory housekeeping failed")
        await asyncio.sleep(_seconds_until(*NIGHTLY_AT))
        night = True
