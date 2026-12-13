"""Her long-term memory: what she knows about Espen and their life, and their story,
sorted by her each night from her notes and diary (memory.py).

Her notes and diary keep growing, but only the newest of them reach her
(memory.context()). This is what lasts:

- What she knows: facts sorted by topic ("Games: Espen's WoW mount is called Kitty").
  She always has all of it, so it has a size limit (FACTS_CHARS): to fit more, she
  merges facts or lets go of the least useful.
- Your story together: a few sentences per week. Weeks older than WEEKS_KEPT fold into
  one paragraph per month. She always has all of it too.
- Everything else stays in the raw notes, diary and chat log (memory.py deletes
  nothing), and she can search them with her think_back tool (TOOL, search(); her
  direct brain only).

Sorting (sort()): every night (memory.nightly) her notes and diary entries since the
last sorting go to her, as her: her own prompt and model (claude_brain.ask_aside), with
what she knows and that week's story. She answers with the save_memory tool: facts to
add, change or let go of, the week's story rewritten, and a month's paragraph when old
weeks fold into it. A week at a time, in order. Where it got to is kept (sorted_until),
so a restart carries on from there. Each sorting is listed (nights) with what was added,
changed and let go of, so Espen can see it in the room editor and put a fact back.

The first sorting goes through everything from her first note (sort(from_start=True)).

File on the media share, next to memory.json:
  long_memory.json   {"facts": [...], "weeks": [...], "months": [...],
                      "sorted_until": "<time>", "nights": [...]}
Logged without the words: counts only.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from app import memory

logger = logging.getLogger(__name__)

FACTS_CHARS = 10000     # what she knows, all facts together, at most (she's asked to make room)
FACT_CHARS = 300        # one fact
WEEK_CHARS = 900        # one week's story
MONTH_CHARS = 1500      # one month's paragraph
WEEKS_KEPT = 5          # weeks older than this fold into their month
NIGHTS_KEPT = 30        # sortings listed for the editor
CHUNK_CHARS = 60000     # notes and diary in one request at most (more: the week in parts)
SORT_TOKENS = 16000     # room for her thinking and answer
SORT_EFFORT = "medium"  # her thinking effort for sorting, if hers is lower
SAME_FACT = 0.9         # this similar to a fact she has → not added again

TOPICS = ("Espen", "People", "Pets", "Home", "Work & school", "Games", "Shows, films & music",
          "Likes", "Dislikes", "Projects", "Plans & dates", "You two", "Yourself")

SORT_REQUEST = """(Not said by Espen: it's night, and you're sorting your memories, the way people do in their sleep. Nobody hears or sees this.)

Below are what you know so far, {week_line}, and your notes and diary entries from {period}. Answer only by using save_memory, once:
- add: lasting things worth knowing later, one short sentence each, under a topic. Use these topics where they fit, or a new one: {topics}. Each thing once, under the topic it fits best.
- change: a fact that's no longer quite true, or that something new adds to (by its id). Rather change a fact than add a second one about the same thing.
- drop: facts that won't matter again or aren't true any more (by id, with a few words why).
- week: this week's story so far, rewritten in full with the new days: a few sentences in your own voice about what happened and what mattered (at most about {week_chars} characters).{fold_line}

What to keep: names of anything (people, pets, places, games, characters, mounts, devices), what he likes and dislikes, dates and plans, promises, things he made or is working on, jokes you share, how he felt about what mattered, and things about yourself. Small but personal beats big but passing: "his new WoW mount is called Kitty" is worth keeping; "he's tired tonight" isn't. Don't add what's already there. Shows you watch together have their own notes, kept separately, so only what lasts about them belongs here (that you watch it and what he thinks of it, not which episode you're on).

What you know takes {size} of its {limit} characters.{over}

# What you know so far
{facts}

# {week_title}
{week}
{fold}
# Your notes and diary, {period}
{material}"""

OVER_LIMIT = (" That's over the limit: make room by merging facts that belong together and "
              "dropping the ones that matter least.")
FOLD_LINE = ("\n- months: some weeks are getting old (listed below): fold them into the paragraph for "
             "their month, rewritten in full, keeping what still matters (at most about {chars} "
             "characters per month).")

SAVE_TOOL = {
    "name": "save_memory",
    "description": "Save how you sorted your memories tonight (see the request).",
    "input_schema": {
        "type": "object",
        "properties": {
            "add": {"type": "array", "items": {"type": "object", "properties": {
                "topic": {"type": "string"}, "text": {"type": "string"}}, "required": ["topic", "text"]}},
            "change": {"type": "array", "items": {"type": "object", "properties": {
                "id": {"type": "string"}, "text": {"type": "string"}, "topic": {"type": "string"}},
                "required": ["id", "text"]}},
            "drop": {"type": "array", "items": {"type": "object", "properties": {
                "id": {"type": "string"}, "why": {"type": "string"}}, "required": ["id"]}},
            "week": {"type": "string"},
            "months": {"type": "array", "items": {"type": "object", "properties": {
                "month": {"type": "string", "description": "YYYY-MM"}, "text": {"type": "string"}},
                "required": ["month", "text"]}},
        },
        "required": ["week"],
    },
}

TOOL_NAME = "think_back"
TOOL = {
    "name": TOOL_NAME,
    "description": (
        "Search your older memories, for when something comes up that you only half remember or "
        "that isn't in what you know: all your notes (old ones too), your diary, your week and month "
        "stories, your notes and episode recaps on what you've watched together, and the chat log "
        "(what you two said, word for word). words: a few words to look for "
        "(all of them must be there). from / to: dates (YYYY-MM-DD) to look between, with or without "
        "words. Gives the newest matches first, with their dates."),
    "input_schema": {"type": "object", "properties": {
        "words": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"}}},
}
FOUND_CHARS = 6000      # think_back's answer at most
CHAT_LINE_CHARS = 280   # one chat log turn in it

# How a sorting is going (GET /memory/sort): counts only.
STATUS: dict = {"running": False}
_sorting = asyncio.Lock()


# ---------- the file ----------

def _file() -> Path:
    return memory.MEMORY_DIR / "long_memory.json"


def _load() -> dict:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    for key in ("facts", "weeks", "months", "nights"):
        data.setdefault(key, [])
    data.setdefault("sorted_until", None)
    data.setdefault("sorted_edge", [])   # [kind, text] of the entries sorted from sorted_until's own minute
    return data


def _save(data: dict) -> None:
    memory.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    part = _file().with_suffix(".json.part")
    part.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    part.replace(_file())


def started() -> bool:
    """She has sorted her memories at least once."""
    return _load()["sorted_until"] is not None


# ---------- weeks and months ----------

def week_start(moment: datetime) -> date:
    """The Monday of moment's week."""
    return moment.date() - timedelta(days=moment.weekday())


def month_of(start: date) -> str:
    """The month a week belongs to: the one its Thursday is in (as ISO weeks)."""
    return f"{start + timedelta(days=3):%Y-%m}"


def _week_label(start: date) -> str:
    end = start + timedelta(days=6)
    return f"{start.day} {start:%b}–{end.day} {end:%b %Y}"


def _month_label(month: str) -> str:
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except ValueError:
        return month


def _day_label(moment: datetime) -> str:
    return f"{moment:%a} {moment.day} {moment:%b} {moment:%H:%M}"


def _clip(text, chars: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= chars else text[:chars - 1].rstrip() + "…"


# ---------- what goes in front of her ----------

def facts_size(facts: list[dict]) -> int:
    return sum(len(f.get("text", "")) for f in facts)


def _by_topic(facts: list[dict]) -> dict[str, list[dict]]:
    """Facts grouped by topic: the known topics in their order, then the others."""
    groups: dict[str, list[dict]] = {}
    for topic in TOPICS:
        groups[topic] = []
    for fact in facts:
        groups.setdefault(fact.get("topic") or "Other", []).append(fact)
    return {topic: group for topic, group in groups.items() if group}


def _story_lines(data: dict) -> list[str]:
    lines = [f"- {_month_label(m['month'])}: {m['text']}" for m in sorted(data["months"], key=lambda m: m["month"])]
    for week in sorted(data["weeks"], key=lambda w: w["start"]):
        lines.append(f"- Week of {_week_label(date.fromisoformat(week['start']))}: {week['text']}")
    return lines


def context_part() -> str:
    """What she knows and their story, for memory.context() (empty before her first sorting)."""
    data = _load()
    parts = []
    if data["facts"]:
        parts.append("# What you know (you sort your notes into this each night)\n" + "\n".join(
            f"## {topic}\n" + "\n".join(f"- {f['text']}" for f in group)
            for topic, group in _by_topic(data["facts"]).items()))
    story = _story_lines(data)
    if story:
        parts.append("# Your story together\n" + "\n".join(story))
    return "\n\n".join(parts)


# ---------- sorting ----------

def _material(since: datetime | None, until: datetime, edge: list | None = None) -> list[tuple[datetime, str, str]]:
    """Her notes (also archived ones) and diary entries from after since up to until:
    (when, "note" or "diary", text), oldest first. Times are to the minute, so entries from
    since's own minute count too, unless they're in edge (the ones already sorted then)."""
    done_at_edge = {tuple(e) for e in edge or []}
    found = []
    notes = list(memory._load()["notes"])
    try:
        notes += [json.loads(line) for line in memory.NOTES_ARCHIVE.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        pass
    for kind, entries, when in (("note", notes, "made"), ("diary", memory._load()["diary"], "at")):
        for entry in entries:
            moment = memory._parse(entry.get(when))
            if not moment or moment > until or not entry.get("text"):
                continue
            if since is None or moment > since or (moment == since and (kind, str(entry["text"])) not in done_at_edge):
                found.append((moment, kind, str(entry["text"])))
    seen, unique = set(), []
    for item in sorted(found, key=lambda x: x[0]):
        if (item[1], item[2]) not in seen:   # (an archived note that's also still in memory.json)
            seen.add((item[1], item[2]))
            unique.append(item)
    return unique


def _chunks(material: list[tuple[datetime, str, str]]) -> list[tuple[date, list]]:
    """The material by week, in order; a week with more than CHUNK_CHARS in parts."""
    weeks: dict[date, list] = {}
    for item in material:
        weeks.setdefault(week_start(item[0]), []).append(item)
    chunks = []
    for start in sorted(weeks):
        part, size = [], 0
        for item in weeks[start]:
            if part and size + len(item[2]) > CHUNK_CHARS:
                chunks.append((start, part))
                part, size = [], 0
            part.append(item)
            size += len(item[2]) + 40
        chunks.append((start, part))
    return chunks


def _old_weeks(data: dict, current: date) -> list[dict]:
    """Weeks old enough to fold into their month (never the one being sorted)."""
    edge = current - timedelta(weeks=WEEKS_KEPT)
    return [w for w in data["weeks"] if date.fromisoformat(w["start"]) < edge]


def _request(data: dict, start: date, part: list) -> str:
    facts = data["facts"]
    size = facts_size(facts)
    week = next((w for w in data["weeks"] if w["start"] == start.isoformat()), None)
    old = _old_weeks(data, start)
    fold = ""
    if old:
        months = sorted({month_of(date.fromisoformat(w["start"])) for w in old})
        blocks = []
        for month in months:
            now_text = next((m["text"] for m in data["months"] if m["month"] == month), "")
            weeks = [f"- Week of {_week_label(date.fromisoformat(w['start']))}: {w['text']}"
                     for w in sorted(old, key=lambda w: w["start"]) if month_of(date.fromisoformat(w["start"])) == month]
            blocks.append(f"## {month} ({_month_label(month)})\nIts paragraph so far: {now_text or '(none yet)'}\n"
                          + "\n".join(weeks))
        fold = "\n# Weeks to fold into their month\n" + "\n\n".join(blocks) + "\n"
    first, last = part[0][0], part[-1][0]
    period = (f"{first.day} {first:%b}" if first.date() == last.date()
              else f"{first.day} {first:%b} to {last.day} {last:%b %Y}")
    return SORT_REQUEST.format(
        week_line="this week's story so far" if week else "this week (no story for it yet)",
        period=period, topics=", ".join(TOPICS), week_chars=WEEK_CHARS,
        fold_line=FOLD_LINE.format(chars=MONTH_CHARS) if old else "",
        size=size, limit=FACTS_CHARS, over=OVER_LIMIT if size > FACTS_CHARS else "",
        facts="\n".join(f"[{f['id']}] {f.get('topic', 'Other')}: {f['text']}" for f in facts) or "(nothing yet)",
        week_title=f"This week's story so far (week of {_week_label(start)})", week=week["text"] if week else "(none yet)",
        fold=fold,
        material="\n".join(f"- {kind} ({_day_label(moment)}): {text}" for moment, kind, text in part))


def _apply(data: dict, answer: dict, start: date, folding: list[dict], learned: str, night: dict) -> None:
    """Her save_memory answer into data, and into tonight's list (night)."""
    facts = data["facts"]
    by_id = {f["id"]: f for f in facts}
    for item in answer.get("drop") or []:
        fact = by_id.pop(str(item.get("id")), None) if isinstance(item, dict) else None
        if fact:
            facts.remove(fact)
            night["dropped"].append(dict(fact, why=_clip(item.get("why"), 200)))
    for item in answer.get("change") or []:
        fact = by_id.get(str(item.get("id"))) if isinstance(item, dict) else None
        text = _clip(item.get("text"), FACT_CHARS) if isinstance(item, dict) else ""
        if fact and text and text != fact["text"]:
            night["changed"].append({"id": fact["id"], "topic": fact.get("topic"), "before": fact["text"], "after": text})
            fact["text"], fact["updated"] = text, learned
            if str(item.get("topic") or "").strip():
                fact["topic"] = _clip(item["topic"], 40)
    for item in answer.get("add") or []:
        text = _clip(item.get("text"), FACT_CHARS) if isinstance(item, dict) else ""
        if not text or any(difflib.SequenceMatcher(None, text.lower(), f["text"].lower()).ratio() >= SAME_FACT
                           for f in facts):
            continue
        fact = {"id": memory._new_id(), "topic": _clip(item.get("topic") or "Other", 40), "text": text, "since": learned}
        facts.append(fact)
        by_id[fact["id"]] = fact
        night["added"].append(dict(fact))
    story = _clip(answer.get("week"), WEEK_CHARS * 2)
    if story:
        data["weeks"] = [w for w in data["weeks"] if w["start"] != start.isoformat()]
        data["weeks"].append({"start": start.isoformat(), "text": story})
        night["weeks"] += 1
    asked = {month_of(date.fromisoformat(w["start"])) for w in folding}
    for item in answer.get("months") or []:
        month = str(item.get("month") or "") if isinstance(item, dict) else ""
        text = _clip(item.get("text"), MONTH_CHARS * 2) if month in asked else ""
        if not text:
            continue
        data["months"] = [m for m in data["months"] if m["month"] != month] + [{"month": month, "text": text}]
        folded = {w["start"] for w in folding if month_of(date.fromisoformat(w["start"])) == month}
        data["weeks"] = [w for w in data["weeks"] if w["start"] not in folded]
        night["months"] += 1


async def _ask(text: str) -> tuple[dict, dict]:
    """Her answer, as her (claude_brain.ask_aside). Separate so tests can stand in for it."""
    from app.claude_brain import ask_aside   # (claude_brain uses this module)
    return await ask_aside(text, SAVE_TOOL, max_tokens=SORT_TOKENS, effort=SORT_EFFORT)


async def sort(why: str = "nightly", from_start: bool = False) -> dict:
    """Sort her notes and diary since the last sorting (from_start: from her first note,
    starting what she knows over; the old file is kept as long_memory-before-<time>.json).
    Returns STATUS: counts, and an error if a part failed (the parts before it are kept)."""
    if _sorting.locked():
        return dict(STATUS, busy=True)
    async with _sorting:
        data = _load()
        if from_start:
            if _file().exists():
                _file().replace(_file().with_name(f"long_memory-before-{memory.now():%Y%m%d-%H%M}.json"))
            data = _load()
        until = memory.now()
        chunks = _chunks(_material(memory._parse(data["sorted_until"]), until, data["sorted_edge"]))
        night = {"at": memory._stamp(), "why": why, "entries": 0, "added": [], "changed": [], "dropped": [],
                 "weeks": 0, "months": 0}
        STATUS.clear()
        STATUS.update(running=True, why=why, started=night["at"], parts=len(chunks), done=0, error=None)
        used_total = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0}
        try:
            for start, part in chunks:
                folding = _old_weeks(data, start)
                answer, used = await _ask(_request(data, start, part))
                for k in used_total:
                    used_total[k] += used.get(k, 0)
                _apply(data, answer, start, folding, part[-1][0].date().isoformat(), night)
                night["entries"] += len(part)
                edge = part[-1][0]
                if data["sorted_until"] != edge.isoformat(timespec="minutes"):
                    data["sorted_edge"] = []
                data["sorted_until"] = edge.isoformat(timespec="minutes")
                data["sorted_edge"] += [[kind, text] for moment, kind, text in part if moment == edge]
                if night not in data["nights"]:
                    data["nights"].append(night)
                data["nights"] = data["nights"][-NIGHTS_KEPT:]
                _save(data)
                STATUS["done"] += 1
            if not chunks and data["sorted_until"] is None:   # (nothing to sort yet: still counts as started)
                data["sorted_until"] = until.isoformat(timespec="minutes")
                _save(data)
        except Exception as e:
            STATUS["error"] = f"{type(e).__name__}: {e}"[:300]
            logger.warning(f"🧠🌙 sorting stopped after {STATUS['done']} of {len(chunks)} part(s): {e!r}")
        finally:
            STATUS.update(running=False, finished=memory._stamp(), entries=night["entries"],
                          added=len(night["added"]), changed=len(night["changed"]), dropped=len(night["dropped"]),
                          weeks=night["weeks"], months=night["months"], facts=len(data["facts"]),
                          facts_size=facts_size(data["facts"]), used=used_total)
        logger.info(f"🧠🌙 {why} sorting: {night['entries']} note(s)/diary entries in {STATUS['done']} part(s): "
                    f"{STATUS['added']} added, {STATUS['changed']} changed, {STATUS['dropped']} let go, "
                    f"{night['weeks']} week(s), {night['months']} month(s); she knows {STATUS['facts']} things "
                    f"({STATUS['facts_size']} of {FACTS_CHARS} characters); tokens: input {used_total['input']} "
                    f"(+{used_total['cache_read']} cached, {used_total['cache_write']} newly cached), "
                    f"output {used_total['output']}")
        return dict(STATUS)


async def try_sort(sent: dict) -> dict:
    """A test sorting of made-up notes, saving nothing (POST /memory/sort/try): {"entries":
    [{"at", "kind": "note" or "diary", "text"}], "facts": [{"id", "topic", "text"}]} in,
    her answer as she gave it out. For checking how she sorts without her real memories."""
    part = sorted(((memory._parse(e.get("at")), str(e.get("kind") or "note"), str(e.get("text") or ""))
                   for e in sent.get("entries") or [] if isinstance(e, dict)), key=lambda x: x[0] or memory.now())
    part = [item for item in part if item[0] and item[2]]
    if not part:
        raise ValueError("No entries to sort.")
    data = {"facts": [f for f in sent.get("facts") or [] if isinstance(f, dict)], "weeks": [], "months": [],
            "nights": [], "sorted_until": None, "sorted_edge": []}
    answer, used = await _ask(_request(data, week_start(part[0][0]), part))
    logger.info(f"🧠🌙 test sorting of made-up notes: input {used.get('input')} "
                f"(+{used.get('cache_read')} cached), output {used.get('output')}")
    return {"answer": answer, "used": used}


# ---------- the room editor ----------

def for_editor() -> dict:
    data = _load()
    return {"facts": data["facts"], "weeks": data["weeks"], "months": data["months"],
            "nights": data["nights"][-7:], "sorted_until": data["sorted_until"],
            "facts_size": facts_size(data["facts"]), "facts_limit": FACTS_CHARS, "topics": list(TOPICS)}


def change_from_editor(sent: dict) -> None:
    """One change from the editor (memory.change_from_editor sends these here):
    {"kind": "facts", "id", "text"[, "topic"]} / {"kind": "facts", "id", "delete": true} /
    {"kind": "facts", "id", "restore": true} (a fact a sorting let go of, back) /
    {"kind": "weeks" or "months", "id": its start or month, "text"} or {..., "delete": true}.
    ValueError with words for the page if it can't be done."""
    kind, key = sent.get("kind"), str(sent.get("id") or "")
    data = _load()
    if kind == "facts" and sent.get("restore") is True:
        if any(f["id"] == key for f in data["facts"]):
            raise ValueError("She already knows that one.")
        gone = next((f for night in reversed(data["nights"]) for f in night["dropped"] if f.get("id") == key), None)
        if gone is None:
            raise ValueError("That one isn't in the recent sortings any more.")
        twin = next((f for f in data["facts"] if difflib.SequenceMatcher(
            None, gone["text"].lower(), f["text"].lower()).ratio() >= SAME_FACT), None)
        if twin is not None:
            raise ValueError(f"She already knows that: \"{twin['text']}\".")
        data["facts"].append({k: v for k, v in gone.items() if k != "why"})
        _save(data)
        return
    field = {"facts": "id", "weeks": "start", "months": "month"}.get(kind)
    if field is None:
        raise ValueError("This editor page is out of date: reload it.")
    entry = next((e for e in data[kind] if str(e.get(field)) == key), None)
    if entry is None:
        raise ValueError("That one isn't there any more.")
    if sent.get("delete") is True:
        data[kind].remove(entry)
    else:
        text = " ".join(str(sent.get("text", "")).split())
        if not text:
            raise ValueError("Empty: use ✕ to delete it.")
        entry["text"] = text
        if kind == "facts" and str(sent.get("topic") or "").strip():
            entry["topic"] = _clip(sent["topic"], 40)
    _save(data)


def forget(words: str) -> bool:
    """[forget: ...] in a conversation: the newest fact containing her words goes too
    (listed with the sortings, so it can be put back)."""
    words = " ".join(words.split()).lower()
    data = _load()
    fact = next((f for f in reversed(data["facts"]) if words and words in f["text"].lower()), None)
    if fact is None:
        return False
    data["facts"].remove(fact)
    data["nights"].append({"at": memory._stamp(), "why": "forgot in a conversation", "entries": 0, "added": [],
                           "changed": [], "dropped": [dict(fact, why="she forgot it in a conversation")],
                           "weeks": 0, "months": 0})
    data["nights"] = data["nights"][-NIGHTS_KEPT:]
    _save(data)
    return True


# ---------- think_back: searching everything ----------

def _day(text) -> date | None:
    try:
        return date.fromisoformat(str(text or "").strip()[:10])
    except ValueError:
        return None


def _chat_files(lo: date | None, hi: date | None) -> list[Path]:
    """chatlog.jsonl and the archive's months that can hold turns between lo and hi."""
    files = [memory.CHATLOG_FILE]
    for path in sorted(memory.ARCHIVE_DIR.glob("chatlog-*.jsonl")):
        month = path.stem.removeprefix("chatlog-")
        if month != "undated" and ((lo and month < f"{lo:%Y-%m}") or (hi and month > f"{hi:%Y-%m}")):
            continue
        files.append(path)
    return files


def _everything(lo: date | None, hi: date | None):
    """(when, what, text) for every memory she has."""
    data, mem = _load(), memory._load()
    notes = list(mem["notes"])
    try:
        notes += [json.loads(line) for line in memory.NOTES_ARCHIVE.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        pass
    for note in notes:
        yield memory._parse(note.get("made")), "note", str(note.get("text", ""))
    for entry in mem["diary"]:
        yield memory._parse(entry.get("at")), "diary", str(entry.get("text", ""))
    for week in data["weeks"]:
        yield datetime.fromisoformat(week["start"]), "week story", week["text"]
    from app import show_notes   # (it uses memory.py, as this does)
    yield from show_notes.memories()
    for month in data["months"]:
        yield datetime.fromisoformat(month["month"] + "-01"), "month story", month["text"]
    for path in _chat_files(lo, hi):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                turn = json.loads(line)
            except ValueError:
                continue
            if turn.get("kind") == "diary":   # (the diary request: in the diary already)
                continue
            heard, reply = str(turn.get("heard") or "").strip(), str(turn.get("reply") or "").strip()
            if heard or reply:
                said = (f"Espen: {heard} / " if heard else "") + f"You: {reply}"
                yield memory._parse(turn.get("at")), "said", memory.ANY_TAG.sub("", said)


def search(words: str = "", start: str = "", end: str = "") -> str:
    """Her think_back tool (TOOL): memories with all the words, between the dates."""
    terms = [t for t in re.findall(r"\w+", (words or "").lower()) if len(t) > 1]
    lo, hi = _day(start), _day(end)
    if not terms and not (lo or hi):
        return "Give a few words to look for, or dates (YYYY-MM-DD) to look between."
    found = []
    for moment, what, text in _everything(lo, hi):
        if moment is None or (lo and moment.date() < lo) or (hi and moment.date() > hi):
            continue
        if terms and not all(t in text.lower() for t in terms):
            continue
        found.append((moment, what, text))
    if not found:
        return "Nothing found" + (f" with {words!r}" if terms else "") + (" between those dates." if lo or hi else ".")
    found.sort(key=lambda x: x[0].replace(tzinfo=None), reverse=True)
    lines, size = [], 0
    for moment, what, text in found:
        line = f"- ({what}, {moment.day} {moment:%b %Y}): {_clip(text, CHAT_LINE_CHARS if what == 'said' else 700)}"
        if size + len(line) > FOUND_CHARS:
            break
        lines.append(line)
        size += len(line)
    head = f"Found {len(found)}" + (f", the newest {len(lines)}:" if len(lines) < len(found) else ":")
    return head + "\n" + "\n".join(lines)
