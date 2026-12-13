"""Her notes on the films and shows she watches with Espen (watch together, watch_mode.py).

How it goes
- Each episode gets her own recap (watch_mode.py: when Espen says the next one starts, or
  when watching stops): what happens in it, in order, with times, who's who, how it ends and
  what she made of it. Recaps sit side by side, one per episode, and are never squeezed into
  one rewritten whole. Watching the same episode again (after a stop) rewrites its recap with
  the earlier one in front of her.
- Besides the recaps she keeps notes on the show as a whole (notes): who's who, the story in
  short, where they stopped and what they think of it. Each stop rewrites them, with the
  notes from before and the new recaps in front of her.
- What the recaps were written from (the subtitle lines and the watcher's notes, with their
  times) is kept too, one file per episode in shows/, so a recap can be written again.
- When they start the same title again, her notes come with her first turn of it, and the
  watcher gets them too (for the names).
- Outside watching, shows from the last few days come in front of each new conversation
  with her notes and the newest episode's recap; older ones by title (context_part). Her
  watch_together tool reads the notes and any episode's recap (read), and her think_back
  search finds them (memories).

Kept apart from her other notes, next to memory.json on the media share (back it up or
delete it there):
  shows.json   {"shows": [{"id", "title", "notes", "made", "updated",
                           "episodes": [{"id", "number" (or null), "watched", "updated",
                                         "minutes", "recap"}]}]}
  shows/<show id>-<episode id>.json   {"lines": [[seconds, text]], "notes": [[seconds, text]]}
The camera page lists them, and Espen can fix or delete the notes and any recap there.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import uuid

from app import memory

logger = logging.getLogger(__name__)

SAME_TITLE = 0.8      # this similar a title (letters and digits only) is the same show
LISTED = 8            # titles listed in front of each conversation (the newest)
RECENT_DAYS = 3       # watched this recently: her notes and the newest recap come along too
RECENT_SHOWN = 2      # ...for at most this many shows
CONTEXT_NOTES = 1500  # her notes on a recent show, in front of a conversation
CONTEXT_RECAP = 2000  # the newest recap of a recent show, in front of a conversation
NOTES_CHARS = 4000    # longest notes kept
RECAP_CHARS = 8000    # longest recap kept
READ_CHARS = 14000    # watch_together's answer at most
TITLE_CHARS = 120


def _file():
    return memory.MEMORY_DIR / "shows.json"


def _material_dir():
    return memory.MEMORY_DIR / "shows"


def _load() -> dict:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"shows": []}
    shows = data.get("shows") if isinstance(data, dict) else None
    shows = [s for s in shows if isinstance(s, dict) and s.get("id")] if isinstance(shows, list) else []
    for show in shows:
        episodes = show.get("episodes")
        show["episodes"] = [e for e in episodes if isinstance(e, dict) and e.get("id")] if isinstance(episodes, list) else []
    return {"shows": shows}


def _save(data: dict) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    spare = path.with_suffix(".json.new")
    spare.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    spare.replace(path)


def _key(title: str) -> str:
    return re.sub(r"[\W_]+", "", (title or "").casefold())


def _match(shows: list[dict], title: str) -> dict | None:
    """The show with this title, also roughly ("Frieren" for "Frieren: Beyond Journey's End")."""
    key = _key(title)
    if not key:
        return None
    for show in shows:
        if _key(show.get("title", "")) == key:
            return show
    best, best_ratio = None, 0.0
    for show in shows:
        other = _key(show.get("title", ""))
        if not other:
            continue
        ratio = difflib.SequenceMatcher(None, key, other).ratio()
        short, long = sorted((key, other), key=len)
        if len(short) >= 5 and long.startswith(short):
            ratio = max(ratio, SAME_TITLE)
        if ratio > best_ratio:
            best, best_ratio = show, ratio
    return best if best_ratio >= SAME_TITLE else None


def _clean_title(title: str) -> str:
    return " ".join((title or "").split())[:TITLE_CHARS]


def find(title: str) -> dict | None:
    """Her notes on this title, if she has some: {"id", "title", "notes", "episodes", ...}."""
    return _match(_load()["shows"], title)


def by_id(show_id: str | None) -> dict | None:
    return next((s for s in _load()["shows"] if show_id and s["id"] == show_id), None)


def _show_for(data: dict, title: str, show_id: str | None) -> dict:
    """The show (by id, else by title), made if it isn't there yet."""
    title = _clean_title(title)
    show = next((s for s in data["shows"] if show_id and s["id"] == show_id), None) or _match(data["shows"], title)
    if show is None:
        stamp = memory._stamp()
        show = {"id": uuid.uuid4().hex[:8], "title": title, "notes": "", "made": stamp, "updated": stamp,
                "episodes": []}
        data["shows"].append(show)
    elif title and not show.get("title"):
        show["title"] = title
    return show


def save(title: str, notes: str, show_id: str | None = None) -> dict:
    """Her new notes on a show as a whole: they replace the ones from before (by id, else by title)."""
    data = _load()
    show = _show_for(data, title, show_id)
    show["notes"], show["updated"] = (notes or "").strip()[:NOTES_CHARS], memory._stamp()
    _save(data)
    logger.info(f"🎬 her notes on a show saved ({len(show['notes'])} characters, {len(data['shows'])} show(s) in all)")
    return dict(show)


def save_episode(title: str, show_id: str | None, episode_id: str | None, number: int | None, recap: str,
                 minutes: int, material: dict | None = None, merge: bool = False) -> tuple[dict, dict]:
    """Her recap of one episode: it replaces that episode's recap from before (by id; with
    merge, also the one with the same number, which she had in front of her). material: what
    it was written from ({"lines": [[s, text]], "notes": [[s, text]]}), kept beside it.
    Returns (the show, the episode)."""
    data = _load()
    show = _show_for(data, title, show_id)
    stamp = memory._stamp()
    episode = next((e for e in show["episodes"] if episode_id and e["id"] == episode_id), None)
    if episode is None and merge and number is not None:
        episode = next((e for e in show["episodes"] if e.get("number") == number), None)
    if episode is None:
        episode = {"id": episode_id or uuid.uuid4().hex[:8], "number": number, "watched": stamp}
        show["episodes"].append(episode)
    if number is not None:
        episode["number"] = number
    episode["recap"] = (recap or "").strip()[:RECAP_CHARS]
    episode["minutes"] = max(int(minutes or 0), int(episode.get("minutes") or 0))
    episode["updated"] = show["updated"] = stamp
    show["episodes"].sort(key=_order)
    _save(data)
    if material is not None:
        try:
            folder = _material_dir()
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{show['id']}-{episode['id']}.json").write_text(
                json.dumps(material, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            logger.warning(f"🎬 couldn't keep what the recap was written from: {e!r}")
    logger.info(f"🎬 her recap of an episode saved ({len(episode['recap'])} characters, "
                f"{len(show['episodes'])} episode(s) of that show)")
    return dict(show), dict(episode)


def material(show_id: str, episode_id: str) -> dict | None:
    """What an episode's recap was written from, if it's kept."""
    try:
        data = json.loads((_material_dir() / f"{show_id}-{episode_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _order(episode: dict):
    """Episodes by number, those without one by when they were watched (after the numbered)."""
    number = episode.get("number")
    return (0, number, "") if isinstance(number, int) else (1, 0, episode.get("watched") or "")


def label(episode: dict) -> str:
    number = episode.get("number")
    if isinstance(number, int):
        return f"Episode {number}"
    return f"The part watched {memory._short_date(episode.get('watched'))}"


def listing() -> list[dict]:
    """All of them, the most recently updated first."""
    return sorted(_load()["shows"], key=lambda s: s.get("updated") or s.get("made") or "", reverse=True)


def date(show: dict) -> str:
    return memory._short_date(show.get("updated") or show.get("made"))


def _clip(text: str, chars: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= chars else text[:chars].rsplit(" ", 1)[0] + " …"


def _newest(show: dict) -> dict | None:
    """The most recently recapped episode (the same minute: the later episode)."""
    episodes = [(i, e) for i, e in enumerate(show["episodes"]) if e.get("recap")]
    newest = max(episodes, key=lambda p: (p[1].get("updated") or "", p[0]), default=None)
    return newest[1] if newest else None


def _last_day(show: dict) -> str:
    """Which episodes were watched on the last day they watched it: "episodes 3, 4 and 5"."""
    last = memory._parse(show.get("updated"))
    if not last:
        return ""
    day = [e for e in show["episodes"] if (memory._parse(e.get("updated")) or last).date() == last.date()]
    numbers = [e["number"] for e in day if isinstance(e.get("number"), int)]
    if numbers and len(numbers) == len(day):
        numbers.sort()
        if len(numbers) == 1:
            return f"episode {numbers[0]}"
        if numbers == list(range(numbers[0], numbers[-1] + 1)):
            return f"episodes {numbers[0]}–{numbers[-1]}"
        return "episodes " + ", ".join(map(str, numbers[:-1])) + f" and {numbers[-1]}"
    return f"{len(day)} episode{'s' if len(day) != 1 else ''}" if day else ""


def context_part() -> str:
    """For the front of each new conversation: shows from the last few days with her notes and
    the newest recap; older ones by title."""
    shows = [s for s in listing() if s.get("title") or s.get("notes") or s["episodes"]][:LISTED]
    if not shows:
        return ""
    at, lines, full = memory.now(), [], 0
    for show in shows:
        title = show.get("title") or "an untitled film or show"
        last = memory._parse(show.get("updated") or show.get("made"))
        days = (at.date() - last.date()).days if last else 99
        when = f"{memory.ago(last, at)}, {memory.when(last)}" if last and days < RECENT_DAYS else f"last {date(show)}"
        what = _last_day(show)
        line = f"- {title} ({when}{', ' + what if what and days < RECENT_DAYS else ''})"
        if days < RECENT_DAYS and full < RECENT_SHOWN:
            full += 1
            if show.get("notes"):
                line += f"\n  Your notes on it: {_clip(show['notes'], CONTEXT_NOTES)}"
            newest = _newest(show)
            if newest:
                line += f"\n  Your recap of {label(newest).lower()}: {_clip(newest['recap'], CONTEXT_RECAP)}"
        lines.append(line)
    return ("# Films and shows you've watched with Espen\n" + "\n".join(lines)
            + "\n(You keep notes on each, and your own recap of every episode: watch_together with action "
              "notes, the title, and an episode number reads them. They come back to you when you watch it again.)")


def read(title: str, episode: int | None = None) -> str:
    """Her notes on a title and her recaps of its episodes, for her watch_together tool."""
    shows = listing()
    if not shows:
        return "You have no notes on anything you've watched with Espen yet."
    show = _match(shows, title) if title else (shows[0] if episode is not None else None)
    if show is None:
        titles = ", ".join(s.get("title") or "untitled" for s in shows[:LISTED])
        return (f"You have no notes on {title!r}. " if title else "Which title? ") + f"You have notes on: {titles}."
    name = show.get("title") or "it"
    recapped = [e for e in show["episodes"] if e.get("recap")]
    if episode is not None:
        found = next((e for e in recapped if e.get("number") == episode), None)
        if found is None:
            have = ", ".join(label(e) for e in recapped) or "none yet"
            return f"You have no recap of episode {episode} of {name}. Your recaps: {have}."
        return (f"Your recap of {label(found).lower()} of {name} (watched {memory._short_date(found.get('watched'))}):\n"
                + found["recap"])
    parts = [f"Your notes on {name} (last updated {date(show)}):\n{show.get('notes') or '(none)'}"]
    if recapped:
        parts.append("Your recaps: " + ", ".join(f"{label(e)} ({memory._short_date(e.get('watched'))})"
                                                 for e in recapped) + ".")
        newest = sorted(recapped, key=lambda e: e.get("updated") or "")[-2:]
        for e in sorted(newest, key=_order):
            parts.append(f"Your recap of {label(e).lower()}:\n{e['recap']}")
        if len(recapped) > len(newest):
            parts.append("(For another episode's recap, ask again with its number.)")
    text = "\n\n".join(parts)
    return text if len(text) <= READ_CHARS else text[:READ_CHARS] + " …"


def memories():
    """(when, what, text) for her think_back search (long_memory.py): her notes on each show,
    and each recap."""
    for show in _load()["shows"]:
        name = show.get("title") or "an untitled film or show"
        if show.get("notes"):
            yield memory._parse(show.get("updated") or show.get("made")), f"your notes on {name}", show["notes"]
        for episode in show["episodes"]:
            if episode.get("recap"):
                yield (memory._parse(episode.get("watched") or episode.get("updated")),
                       f"your recap of {label(episode).lower()} of {name}", episode["recap"])


# ---------- the camera page ----------

def for_page() -> list[dict]:
    return [{"id": s["id"], "title": s.get("title", ""), "notes": s.get("notes", ""), "updated": date(s),
             "episodes": [{"id": e["id"], "number": e.get("number"), "label": label(e), "recap": e.get("recap", ""),
                           "watched": memory._short_date(e.get("watched")), "minutes": e.get("minutes") or 0}
                          for e in s["episodes"]]}
            for s in listing()]


def change_from_page(body: dict) -> tuple[bool, str]:
    """Espen fixed or deleted something:
    {do: "save", id, title, notes} or {do: "delete", id}: the show (all of it);
    {do: "save_episode", id, episode, number, recap} or {do: "delete_episode", id, episode}: one recap."""
    data = _load()
    show = next((s for s in data["shows"] if s["id"] == body.get("id")), None)
    if show is None:
        return False, "Those notes aren't there any more."
    do = body.get("do")
    if do == "delete":
        data["shows"].remove(show)
        _save(data)
        for e in show["episodes"]:
            _forget_material(show["id"], e["id"])
        logger.info("🎬 notes on a show deleted on the camera page")
        return True, "Deleted."
    if do == "save":
        title = _clean_title(str(body.get("title") or ""))
        if not title:
            return False, "It needs a title, so she can find it again."
        show["title"] = title
        show["notes"] = str(body.get("notes") or "").strip()[:NOTES_CHARS]
        show["updated"] = memory._stamp()
        _save(data)
        logger.info("🎬 notes on a show changed on the camera page")
        return True, "Saved."
    if do in ("save_episode", "delete_episode"):
        episode = next((e for e in show["episodes"] if e["id"] == body.get("episode")), None)
        if episode is None:
            return False, "That recap isn't there any more."
        if do == "delete_episode":
            show["episodes"].remove(episode)
            _save(data)
            _forget_material(show["id"], episode["id"])
            logger.info("🎬 a recap deleted on the camera page")
            return True, "Deleted."
        number = body.get("number")
        try:
            number = int(number) if number not in (None, "") else None
        except (TypeError, ValueError):
            return False, "The episode number should be a number (or empty)."
        episode["number"] = number
        episode["recap"] = str(body.get("recap") or "").strip()[:RECAP_CHARS]
        show["episodes"].sort(key=_order)
        _save(data)
        logger.info("🎬 a recap changed on the camera page")
        return True, "Saved."
    return False, "Unknown change."


def _forget_material(show_id: str, episode_id: str) -> None:
    try:
        (_material_dir() / f"{show_id}-{episode_id}.json").unlink(missing_ok=True)
    except OSError:
        pass
