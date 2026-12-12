"""Her notes on the films and shows she watches with Espen (watch together, watch_mode.py).

How it goes
- When watching stops (a break too), she's asked in her own conversation, never out loud,
  for her notes on it: what has happened so far, who's who, where they stopped, and what she
  thinks of it. They replace her notes on that title from before, which come with the
  request so she can build on them.
- When they start the same title again, her notes come with her first turn of it, and the
  watcher gets them too (for the names).
- Outside watching, the titles are listed in front of each new conversation (context_line),
  and her watch_together tool can read a title's notes when it comes up (read).

Kept apart from her other notes, in shows.json next to memory.json on the media share
(back it up or delete it there):
  {"shows": [{"id", "title", "notes", "made", "updated"}]}
The camera page lists them, and Espen can fix a title or the notes, or delete them there.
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
NOTES_CHARS = 4000    # longest notes kept
TITLE_CHARS = 120


def _file():
    return memory.MEMORY_DIR / "shows.json"


def _load() -> dict:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"shows": []}
    shows = data.get("shows") if isinstance(data, dict) else None
    return {"shows": [s for s in shows if isinstance(s, dict) and s.get("id")] if isinstance(shows, list) else []}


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


def find(title: str) -> dict | None:
    """Her notes on this title, if she has some: {"id", "title", "notes", "made", "updated"}."""
    return _match(_load()["shows"], title)


def save(title: str, notes: str, show_id: str | None = None) -> dict:
    """Her new notes on a show: they replace the ones from before (by id, else by title)."""
    data = _load()
    title = " ".join((title or "").split())[:TITLE_CHARS]
    notes = (notes or "").strip()[:NOTES_CHARS]
    show = next((s for s in data["shows"] if show_id and s["id"] == show_id), None) or _match(data["shows"], title)
    stamp = memory._stamp()
    if show is None:
        show = {"id": uuid.uuid4().hex[:8], "title": title, "made": stamp}
        data["shows"].append(show)
    elif title and not show.get("title"):
        show["title"] = title
    show["notes"], show["updated"] = notes, stamp
    _save(data)
    logger.info(f"🎬 her notes on a show saved ({len(notes)} characters, {len(data['shows'])} show(s) in all)")
    return dict(show)


def listing() -> list[dict]:
    """All of them, the most recently updated first."""
    return sorted(_load()["shows"], key=lambda s: s.get("updated") or s.get("made") or "", reverse=True)


def date(show: dict) -> str:
    return memory._short_date(show.get("updated") or show.get("made"))


def context_line() -> str:
    """For the front of each new conversation: what they've been watching (titles only)."""
    shows = [s for s in listing() if s.get("title")][:LISTED]
    if not shows:
        return ""
    return ("# Films and shows you've watched with Espen\n"
            + "\n".join(f"- {s['title']} (last {date(s)})" for s in shows)
            + "\n(You wrote notes on each. They come back to you when you watch it again.)")


def read(title: str) -> str:
    """Her notes on a title, for her watch_together tool."""
    shows = listing()
    if not shows:
        return "You have no notes on anything you've watched with Espen yet."
    show = _match(shows, title) if title else None
    if show is None:
        titles = ", ".join(s.get("title") or "untitled" for s in shows[:LISTED])
        return (f"You have no notes on {title!r}. " if title else "Which title? ") + f"You have notes on: {titles}."
    return f"Your notes on {show.get('title') or 'it'} (last updated {date(show)}):\n{show.get('notes', '')}"


# ---------- the camera page ----------

def for_page() -> list[dict]:
    return [{"id": s["id"], "title": s.get("title", ""), "notes": s.get("notes", ""), "updated": date(s)}
            for s in listing()]


def change_from_page(body: dict) -> tuple[bool, str]:
    """{do: "save", id, title, notes} or {do: "delete", id}: Espen fixed or deleted one."""
    data = _load()
    show = next((s for s in data["shows"] if s["id"] == body.get("id")), None)
    if show is None:
        return False, "Those notes aren't there any more."
    if body.get("do") == "delete":
        data["shows"].remove(show)
        _save(data)
        logger.info("🎬 notes on a show deleted on the camera page")
        return True, "Deleted."
    if body.get("do") == "save":
        title = " ".join(str(body.get("title") or "").split())[:TITLE_CHARS]
        if not title:
            return False, "It needs a title, so she can find it again."
        show["title"] = title
        show["notes"] = str(body.get("notes") or "").strip()[:NOTES_CHARS]
        show["updated"] = memory._stamp()
        _save(data)
        logger.info("🎬 notes on a show changed on the camera page")
        return True, "Saved."
    return False, "Unknown change."
