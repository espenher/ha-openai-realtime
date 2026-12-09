"""Watching a film together: Lola watches along, and says something now and then.

How it goes
- Espen starts it on the camera page ("Watch together") or by asking her (her
  watch_together tool). It needs her direct brain, since she sees the pictures herself, and
  for the TV the room webcam's switch on.
- For the TV, the pictures come from the room camera (her eyes, watch_room.py): it turns to
  the TV, and the TV is cut out of its picture by four corners set on the camera page and
  straightened. (Or, with tv_camera "webcam", from a USB webcam on his PC, as below.)
- Otherwise LolaPC on his PC sends a picture of the film every so often (POST /pc/watch on
  the avatar server): from the USB webcam pointed at the TV, cut out by its corners, or for a
  film on his PC from his screen. LolaPC sends one about every EVERY_S seconds while the picture changes, sooner at a
  scene cut (never closer than SOONEST_S), and nothing while it stays the same. 640x360 is
  about 300 tokens.
- A cheap model (WATCHER_MODEL) looks at each picture. It writes one line about what's on
  screen for the film's notes, and rates how much of a moment it is (0-3).
- When something is worth a remark (CHATTINESS), enough time has passed since her last one,
  and she's free, she gets a turn. It comes with the newest pictures and the notes she
  hasn't had yet. She says something short, or answers [quiet].
- When he talks to her while they watch, her turn gets the same (for_turn), so she knows
  what's on.
- While they watch, her conversation stays open (WATCH_IDLE_S), so she remembers the film
  so far and what she said. Its cache lasts an hour (claude_brain.py), which is cheaper for
  turns minutes apart.

It stops when he says so, when the webcam switch goes off (TV), when LolaPC stops sending
(NO_PC_S), or after MAX_S.

A stop can be a break (a dog walk): starting again within RESUME_S carries on with the same
film, its notes and its clock (the break not counted), unless he gives a different title or
picks "New film" on the camera page (forget). During the first WATCH_IDLE_S of a break her
conversation stays open too, so she still has what she said.

Settings kept in /data/watch.json: where (tv/pc), which camera watches the TV (tv_camera:
room or webcam), the TV's corners in each (corners: webcam; room_corners and room_view: the
room camera), how chatty she is.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import pathlib
import time
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable

from aiohttp import web

from app.pc_link import PC_LINK
from app.watch_room import ROOM_TV

logger = logging.getLogger(__name__)

SETTINGS_FILE = pathlib.Path(os.environ.get("WATCH_SETTINGS", "/data/watch.json"))
WATCHER_MODEL = "claude-haiku-5-5"
PLACES = ("tv", "pc")          # tv: the TV (the room camera, or a webcam pointed at it); pc: his PC screen
TV_CAMERAS = ("room", "webcam")  # what watches the TV: the room camera (watch_room.py), or LolaPC's USB webcam
EVERY_S = 30                   # a picture about this often while the picture changes...
SOONEST_S = 10                 # ...sooner at a scene cut, but never closer than this
PICTURE_WIDTH = 640            # (16:9 from the TV: 640x360, about 300 tokens)
NO_PC_S = 90                   # nothing from LolaPC for this long: watching is over
MIND_S = 10                    # how often that (and the webcam switch, every third time) is checked
MAX_S = 4 * 3600               # nobody watches for longer than this
RESUME_S = 3 * 3600            # starting again within this long after a stop carries on with the film
WATCH_IDLE_S = 1800            # her conversation stays open this long between turns while watching (and on a break)
FIRST_REMARK_S = 120           # no remarks in the first two minutes (titles, settling in)
NOTES_PER_LOOK = 10            # recent notes the watcher gets with each picture
NEWEST_PICTURES = 2            # pictures that come with her turn
CHATTINESS = {                 # moment needed (0-3), and seconds since her last remark
    "quiet": (3, 900),
    "normal": (2, 360),
    "chatty": (2, 150),
}
WATCHER_TIMEOUT_S = 20
API_KEY_ENV = "LOLA_BRAIN_API_KEY"      # the same key as her direct brain
BASE_URL_ENV = "LOLA_BRAIN_BASE_URL"    # (tests)

# The watcher only describes: it never speaks to Espen, and has none of her character.
WATCHER_PROMPT = (
    "You help someone keep track of a film or show while it plays. Each message has one new "
    "picture from it: a photo of the TV taken from the sofa, or a screenshot. It may come with "
    "the title and the notes so far. Reply with JSON only:\n"
    "- seen: one short line (under 20 words) on what's on screen now. Be concrete: who, "
    "where, what's happening, and any on-screen text that matters. Use names from the notes "
    "when it's clearly the same person.\n"
    "- moment: 0 nothing new; 1 a new scene or small change; 2 something a viewer might "
    "remark on (a striking image, a funny, tense or sad moment, an important new character); "
    "3 a big moment (a twist, a death, a shock, a reveal, the end credits).\n"
    "- why: a few words on what makes it a moment; empty when moment is 0.\n"
    "Describe only what the picture and notes show. Don't guess at the plot. A picture that "
    "is dark, blurry or only shows a menu or an ad is moment 0, and seen says so.")
NOTE_SCHEMA = {
    "type": "object",
    "properties": {"seen": {"type": "string"}, "moment": {"type": "integer"}, "why": {"type": "string"}},
    "required": ["seen", "moment", "why"],
    "additionalProperties": False,
}

# Her turn to remark (the notes and pictures come with it: for_turn). He sees the same screen,
# so a description of it is no use to him: this asks for a reaction instead. (How she reacts,
# her taste and humour, is up to her own prompt.)
REMARK = ("(Not said by the user. You're watching with Espen, and something just happened: {why}. "
          "He sees the same screen, so don't describe what's on it. If it gives you a reaction, say it "
          "in a sentence or two while the film plays on: what you think or feel about it, a guess about "
          "what's coming, a take on a character, a joke. If you know the film, never give away anything "
          "that hasn't happened yet. If you have no reaction, reply only [quiet].)")


@dataclass
class Note:
    at_s: float     # seconds into watching
    seen: str
    moment: int
    why: str = ""   # what makes it a moment (for her remark)


def clock(seconds: float) -> str:
    seconds = int(seconds)
    h, m, s = seconds // 3600, seconds // 60 % 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class WatchMode:
    def __init__(self) -> None:
        self.settings = {"where": "tv", "corners": None, "chattiness": "normal",
                         "tv_camera": None, "room_view": None, "room_corners": None}
        self._load()
        self.on = False
        self.where = self.settings["where"]
        self.source = ""            # where the pictures come from now: "room" (watch_room.py) or "pc" (LolaPC)
        self.title = ""
        self.started = 0.0          # time.monotonic()
        self.notes: list[Note] = []
        self.pictures = 0
        self.remarks = 0
        self.dark = False           # LolaPC says the picture is black (TV off?)
        self._paused_at = 0.0       # when it was stopped, if it can be carried on (time.monotonic(), 0: no)
        self._watched_s = 0.0       # ...and how far into watching that was
        self._heard_pc = 0.0
        self._newest: deque[tuple[float, bytes]] = deque(maxlen=NEWEST_PICTURES)
        self._told = 0              # notes her conversation has had
        self._shown_at = -1.0       # the newest picture she's had (seconds into watching)
        self._asked_at = 0.0        # when she last got a turn to remark (time.monotonic())
        self._wait_s = 0.0          # ...and how long until the next one may come
        self._remarking = False
        self._pending: tuple[float, bytes] | None = None
        self._looking: asyncio.Task | None = None
        self._minder: asyncio.Task | None = None
        self._used = {"looks": 0, "input": 0, "output": 0}
        self._client = None
        self._structured = True     # the watcher answers in checked JSON (output_config.format)
        # Set by websocket_handler: give her a turn to remark → "ok…", "quiet", "busy"…
        self.on_remark: Callable[[str], Awaitable[str]] | None = None
        # Set by cameras.py: tell the camera page something changed.
        self.on_change: Callable[[], Awaitable[None]] | None = None

    # ---------- settings ----------

    def _load(self) -> None:
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if saved.get("where") in PLACES:
            self.settings["where"] = saved["where"]
        if saved.get("chattiness") in CHATTINESS:
            self.settings["chattiness"] = saved["chattiness"]
        self.settings["corners"] = _corners(saved.get("corners"))
        if saved.get("tv_camera") in TV_CAMERAS:
            self.settings["tv_camera"] = saved["tv_camera"]
        self.settings["room_view"] = _view(saved.get("room_view"))
        self.settings["room_corners"] = _corners(saved.get("room_corners"))

    def _save(self) -> None:
        try:
            SETTINGS_FILE.write_text(json.dumps(self.settings), encoding="utf-8")
        except OSError as e:
            logger.warning(f"🎬 couldn't save the watch settings: {e!r}")

    def change(self, chattiness: str | None = None, corners=None, whole: bool = False, tv_camera: str | None = None,
               room_corners=None, room_whole: bool = False, room_view=None) -> None:
        """The camera page changed a setting (corners reach LolaPC with its next picture; the
        room camera's are used from its next check)."""
        if chattiness in CHATTINESS:
            self.settings["chattiness"] = chattiness
        if whole:
            self.settings["corners"] = None
        elif corners is not None:
            self.settings["corners"] = _corners(corners)
        if tv_camera in TV_CAMERAS:
            self.settings["tv_camera"] = tv_camera
        if room_view is not None:
            self.settings["room_view"] = _view(room_view)
        if room_whole:
            self.settings["room_corners"] = None
        elif room_corners is not None:
            self.settings["room_corners"] = _corners(room_corners)
        self._save()

    def camera(self) -> str:
        """What watches the TV: "room" (the room camera) unless it isn't set up or he picked the webcam."""
        if self.settings.get("tv_camera") == "webcam" or not ROOM_TV.usable:
            return "webcam"
        return "room"

    def _source_for(self, where: str) -> str:
        return "room" if where == "tv" and self.camera() == "room" else "pc"

    # ---------- starting and stopping ----------

    async def start(self, where: str | None = None, title: str | None = None) -> tuple[bool, str]:
        """Start watching (or carry on after a break), or change the title or place while
        watching. Returns (ok, what to say)."""
        where = where if where in PLACES else self.settings["where"]
        title = title.strip()[:120] if title is not None else None
        if self.on and title is not None:
            self.title = title
        source = self._source_for(where)
        if self.on and where == self.where and source == self.source:
            await self._changed()
            return True, f"Watching {self._what()}."
        from app.claude_brain import DIRECT   # (here: claude_brain imports this module)
        if not await DIRECT.wanted():
            return False, "Watching needs her direct brain (input_boolean.lola_direct_brain), and it's off."
        if source == "room":
            if self.settings["room_view"] is None and ROOM_TV.eyes.turning is not None:
                return False, ("The room camera doesn't know where the TV is yet. On the camera page (Lola camera), "
                               "under Watch together, turn it to the TV and set the TV's corners.")
            problem = await ROOM_TV.start(self)
            if problem:
                return False, problem
            if self.on and self.source == "pc" and PC_LINK.connected:   # (it was LolaPC's pictures until now)
                asyncio.create_task(PC_LINK.ask({"what": "watch", "on": False}, 5))
        else:
            if not PC_LINK.connected:
                return False, "LolaPC isn't running on Espen's PC, and the pictures come from there."
            if where == "tv":
                from app.cameras import CAMERAS, WEBCAM_ENTITY, WEBCAM_SWITCH
                if WEBCAM_ENTITY:
                    return False, ("Watching the TV uses the room camera or the USB webcam on Espen's PC. A Home "
                                   f"Assistant camera ({WEBCAM_ENTITY}) can't do it yet.")
                if await CAMERAS._switch_state() != "on":
                    return False, f"The webcam is switched off ({WEBCAM_SWITCH}), so she can't watch the TV."
            reply = await PC_LINK.ask(self._job(where), timeout=15)
            if reply is None:
                return False, "Espen's PC didn't answer in time."
            if reply.get("error"):
                return False, str(reply["error"])[:300]
            if reply.get("what") != "watch":
                return False, "LolaPC on Espen's PC is an older version that can't watch. Restart it (Start Lola PC.bat)."
            if self.on and self.source == "room":   # (it was the room camera's pictures until now)
                await ROOM_TV.stop()
        self.source = source
        starting = not self.on
        resume = starting and self._resumes(title)
        self.on, self.where = True, where
        self.settings["where"] = where
        self._save()
        self._heard_pc = time.monotonic()
        if starting:
            if resume:   # after a break: same notes and counts, the clock goes on from where it stopped
                self.title = title or self.title
                self.started = time.monotonic() - self._watched_s
            else:
                self.title = title or ""
                self.started = time.monotonic()
                self.notes, self.pictures, self.remarks = [], 0, 0
                self._told, self._shown_at = 0, -1.0
                self._used = {"looks": 0, "input": 0, "output": 0}
            self.dark, self._paused_at = False, 0.0
            self._newest.clear()
            self._asked_at, self._wait_s = time.monotonic(), FIRST_REMARK_S
            self._minder = asyncio.create_task(self._mind())
        logger.info(f"🎬 {'carrying on' if resume else 'watching'} "
                    + ("the TV (room camera)" if source == "room" else "the TV (webcam)" if where == "tv" else "his PC screen")
                    + (" (with a title)" if self.title else "") + f", {self.settings['chattiness']}"
                    + (f", {clock(self._watched_s)} in, {len(self.notes)} notes kept" if resume else ""))
        await self._changed()
        if resume:
            return True, (f"Carrying on with {self._what()}, {clock(self._watched_s)} in. The notes from "
                          "before the break are kept.")
        return True, f"Watching {self._what()}. Pictures come every so often, with notes on what's been on screen."

    def _resumes(self, title: str | None) -> bool:
        """Starting again soon after a stop carries on with that film, unless it's another one."""
        if not self._paused_at or time.monotonic() - self._paused_at > RESUME_S:
            return False
        return not title or not self.title or title.casefold() == self.title.casefold()

    async def forget(self) -> None:
        """Espen wants a new film next time, not the one he stopped (the camera page's "New film")."""
        if not self.on:
            self._paused_at, self.title = 0.0, ""
            await self._changed()

    async def stop(self, why: str, can_resume: bool = True) -> None:
        if not self.on:
            return
        self.on = False
        self._watched_s = time.monotonic() - self.started
        self._paused_at = time.monotonic() if can_resume else 0.0
        for task in (self._minder, self._looking):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self._pending = None
        if self.source == "room":
            await ROOM_TV.stop()
        elif PC_LINK.connected:
            asyncio.create_task(PC_LINK.ask({"what": "watch", "on": False}, 5))
        u = self._used
        logger.info(f"🎬 stopped watching ({why}) after {clock(self._watched_s)}: "
                    f"{self.pictures} pictures, {u['looks']} looked at (input {u['input']}, output {u['output']} "
                    f"tokens), {self.remarks} remark(s)")
        await self._changed()

    def _what(self) -> str:
        film = f'"{self.title}"' if self.title else "a film"
        return f"{film} on {'the TV' if self.where == 'tv' else 'his PC'}"

    def _job(self, where: str) -> dict:
        """What LolaPC is told (when it starts, and with every answer to its pictures)."""
        return {"what": "watch", "on": True, "source": "webcam" if where == "tv" else "screen",
                "corners": self.settings["corners"] if where == "tv" else None,
                "every_s": EVERY_S, "soonest_s": SOONEST_S, "width": PICTURE_WIDTH}

    async def _mind(self) -> None:
        """Stops watching when LolaPC goes quiet, the webcam is switched off, or it's been too long."""
        checks = 0
        while self.on:
            await asyncio.sleep(MIND_S)
            checks += 1
            if time.monotonic() - self._heard_pc > NO_PC_S:
                await self.stop("the room camera stopped sending pictures" if self.source == "room"
                                else "LolaPC stopped sending pictures")
            elif time.monotonic() - self.started > MAX_S:
                await self.stop("it's been four hours", can_resume=False)
            elif self.where == "tv" and checks % 3 == 0:
                from app.cameras import CAMERAS
                if await CAMERAS._switch_state() == "off":
                    await self.stop("the webcam was switched off")

    async def _changed(self) -> None:
        if self.on_change is not None:
            try:
                await self.on_change()
            except Exception:
                pass

    # ---------- pictures from the room camera (watch_room.py) ----------

    def heard(self) -> None:
        """Pictures are coming (from the room camera)."""
        self._heard_pc = time.monotonic()

    async def set_dark(self, dark: bool) -> None:
        if dark != self.dark:
            self.dark = dark
            await self._changed()

    async def room_picture(self, jpeg: bytes) -> None:
        if self.on and self.source == "room":
            await self._picture(jpeg)

    # ---------- pictures from LolaPC ----------

    async def handle_pc(self, request: web.Request) -> web.Response:
        """POST /pc/watch {frame (base64 JPEG, or none: just checking in), why, dark}: LolaPC's
        pictures. The answer says whether to go on, with the settings it should use."""
        try:
            data = await request.json()
        except ValueError:
            return web.json_response({"watching": False}, status=400)
        if not self.on or self.source != "pc":
            return web.json_response({"watching": False})
        self._heard_pc = time.monotonic()
        dark = bool(data.get("dark"))
        if dark != self.dark:
            self.dark = dark
            await self._changed()
        if data.get("frame"):
            try:
                jpeg = base64.b64decode(data["frame"])
            except (ValueError, TypeError):
                jpeg = b""
            if jpeg.startswith(b"\xff\xd8"):
                await self._picture(jpeg)
        return web.json_response({"watching": True, **self._job(self.where)})

    async def _picture(self, jpeg: bytes) -> None:
        at_s = time.monotonic() - self.started
        self._newest.append((at_s, jpeg))
        self.pictures += 1
        if self._looking is not None and not self._looking.done():
            self._pending = (at_s, jpeg)   # the watcher is busy: it takes the newest next
        else:
            self._looking = asyncio.create_task(self._look_at(at_s, jpeg))
        await self._changed()

    async def _look_at(self, at_s: float, jpeg: bytes) -> None:
        while self.on:
            try:
                note = await self._ask_watcher(at_s, jpeg)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"🎬 the watcher failed: {e!r}")
                note = None
            if note is not None and self.on:
                self.notes.append(note)
                self._maybe_remark(note)
                await self._changed()
            if self._pending is None:
                return
            (at_s, jpeg), self._pending = self._pending, None

    # ---------- the watcher (a cheap model) ----------

    def _anthropic(self):
        if self._client is None:
            key = os.environ.get(API_KEY_ENV, "")
            if not key:
                raise RuntimeError("no API key (lola_brain_api_key)")
            import anthropic
            self._client = anthropic.AsyncAnthropic(api_key=key, base_url=os.environ.get(BASE_URL_ENV) or None,
                                                    timeout=WATCHER_TIMEOUT_S, max_retries=1)
        return self._client

    async def _ask_watcher(self, at_s: float, jpeg: bytes) -> Note | None:
        head = f"Title: {self.title or 'not known'}. Watched so far: {clock(at_s)}."
        recent = self.notes[-NOTES_PER_LOOK:]
        if recent:
            head += "\nNotes so far, oldest first:\n" + "\n".join(f"{clock(n.at_s)} {n.seen}" for n in recent)
        request = {
            "model": WATCHER_MODEL, "max_tokens": 300, "system": WATCHER_PROMPT,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": head},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(jpeg).decode("ascii")}},
                {"type": "text", "text": "The new picture is above."},
            ]}],
        }
        if self._structured:
            request["output_config"] = {"format": {"type": "json_schema", "schema": NOTE_SCHEMA}}
        try:
            message = await self._anthropic().messages.create(**request)
        except Exception as e:
            if not self._structured or getattr(e, "status_code", None) != 400:
                raise
            self._structured = False   # (a model without checked JSON: just asked for it)
            logger.info(f"🎬 {WATCHER_MODEL} refused checked JSON, asking without it: {e!r}")
            request.pop("output_config")
            message = await self._anthropic().messages.create(**request)
        usage = message.usage
        self._used["looks"] += 1
        self._used["input"] += usage.input_tokens or 0
        self._used["output"] += usage.output_tokens or 0
        if self._used["looks"] % 20 == 0:
            logger.info(f"🎬 {self._used['looks']} pictures looked at: input {self._used['input']}, "
                        f"output {self._used['output']} tokens")
        text = "".join(b.text for b in message.content if b.type == "text")
        try:
            data = json.loads(text[text.index("{"):text.rindex("}") + 1])
        except ValueError:
            logger.warning("🎬 the watcher's answer wasn't JSON")
            return None
        try:
            moment = min(3, max(0, int(data.get("moment") or 0)))
        except (TypeError, ValueError):
            moment = 0
        seen = " ".join(str(data.get("seen") or "").split())[:200]
        if not seen:
            return None
        if moment >= 2:
            logger.info(f"🎬 moment {moment} at {clock(at_s)}")
        return Note(at_s, seen, moment, " ".join(str(data.get("why") or "").split())[:150])

    # ---------- her remarks ----------

    def _maybe_remark(self, note: Note) -> None:
        need, wait_s = CHATTINESS.get(self.settings["chattiness"], CHATTINESS["normal"])
        if note.moment < need or self._remarking or self.on_remark is None:
            return
        if time.monotonic() - self._asked_at < self._wait_s:
            return
        self._remarking = True
        asyncio.create_task(self._remark(note, wait_s))

    async def _remark(self, note: Note, wait_s: float) -> None:
        try:
            result = await self.on_remark(REMARK.format(why=note.why or note.seen))
        except Exception as e:
            logger.warning(f"🎬 her remark failed: {e!r}")
            result = "failed"
        finally:
            self._remarking = False
        if result.startswith("ok"):
            self.remarks += 1
            self._asked_at, self._wait_s = time.monotonic(), wait_s
        elif result == "quiet":   # she chose to say nothing: she may get the next moment sooner
            self._asked_at, self._wait_s = time.monotonic(), wait_s / 2
        logger.info(f"🎬 her turn to remark (moment {note.moment}): {result}")
        await self._changed()

    # ---------- what her turns get while watching (claude_brain.py) ----------

    def for_turn(self) -> tuple[str, list[bytes], tuple[int, float]]:
        """(a note on the film, its newest pictures, a mark for told()) for her next turn: the
        notes and pictures she hasn't had yet. Nothing when not watching."""
        if not self.on:
            return "", [], (self._told, self._shown_at)
        new = self.notes[self._told:]
        pictures = [(at, jpeg) for at, jpeg in self._newest if at > self._shown_at]
        text = f"(Watching {self._what()} with Espen, {clock(time.monotonic() - self.started)} in."
        if new:
            text += (" What's been on screen since you were last told, oldest first:" if self._told
                     else " Notes on what's been on screen so far, one per picture, oldest first:")
            text += "".join(f"\n{clock(n.at_s)} {n.seen}" for n in new)
        if pictures:
            text += f"\nThe newest picture{'s' if len(pictures) > 1 else ''} from it, at " + \
                    ", ".join(clock(at) for at, _ in pictures) + ", are in front of you.)"
        else:
            text += ")"
        mark = (len(self.notes), pictures[-1][0] if pictures else self._shown_at)
        return text, [jpeg for _, jpeg in pictures], mark

    def told(self, mark: tuple[int, float]) -> None:
        """Her turn with for_turn()'s note went through."""
        self._told, self._shown_at = max(self._told, mark[0]), max(self._shown_at, mark[1])

    def new_conversation(self) -> None:
        """Her conversation started over: she gets all the notes again."""
        self._told, self._shown_at = 0, -1.0

    def conversation_idle_s(self) -> float | None:
        """How long her conversation stays open between turns while watching, and early in a
        break (claude_brain.py). None: the usual."""
        if self.on or (self._paused_at and time.monotonic() - self._paused_at < WATCH_IDLE_S):
            return WATCH_IDLE_S
        return None

    # ---------- the camera page ----------

    def status(self) -> dict:
        paused = not self.on and self._resumes(None)
        return {
            "on": self.on, "where": self.where if self.on else self.settings["where"], "title": self.title,
            "chattiness": self.settings["chattiness"], "corners": self.settings["corners"],
            "tv_camera": self.camera(), "room_usable": ROOM_TV.usable,
            "room_view": self.settings["room_view"], "room_corners": self.settings["room_corners"],
            "seconds": int(time.monotonic() - self.started) if self.on else 0,
            "pictures": self.pictures, "remarks": self.remarks, "dark": self.dark,
            "last_note": self.notes[-1].seen if self.notes else "",
            # stopped a while ago and can be carried on: how far in, and the title
            "paused": {"seconds": int(self._watched_s), "title": self.title} if paused else None,
        }

    def newest_picture(self) -> bytes | None:
        return self._newest[-1][1] if self._newest else None


def _view(value) -> list[float] | None:
    """[pan, tilt]: where the room camera faces the TV (eyes.py's degrees), or None."""
    try:
        pan, tilt = (round(float(v), 1) for v in value)
    except (TypeError, ValueError):
        return None
    return [pan, tilt]


def _corners(value) -> list[list[float]] | None:
    """Four [x, y] corners, 0 to 1 across the camera's picture (top left, top right, bottom
    right, bottom left), or None for the whole picture."""
    try:
        corners = [[min(1.0, max(0.0, float(x))), min(1.0, max(0.0, float(y)))] for x, y in value]
    except (TypeError, ValueError):
        return None
    return corners if len(corners) == 4 else None


WATCH = WatchMode()
