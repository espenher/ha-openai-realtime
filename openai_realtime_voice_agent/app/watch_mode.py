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
- With the room camera, the subtitles are read off the TV too (subtitles.py), every line as
  it comes (heard_line). They go to the watcher with its next picture, and to her with her
  next turn, in quotes among the notes.
- The watcher also keeps a short story so far (STORY_PROMPT), written again every
  STORY_EVERY notes or STORY_LINES lines. It gets that with each picture, so it keeps the
  names straight, and she gets it when there's more that's new than a turn should carry
  (TURN_ITEMS), e.g. in a new conversation.
- Episodes: when Espen says the next one starts, she marks it (her watch_together tool,
  mark_episode; or the camera page's "Next episode"), and says which one it is when she knows.
  Times in her recaps count from the episode's start.
- Every episode gets her own recap (RECAP_REQUEST, through claude_brain.ask_aside: her prompt
  and model, outside her conversation): when the next one starts, and when watching stops. It
  is written from everything in it (every subtitle line and every note on the picture, with
  their times), what they said meanwhile, and RECAP_PICTURES pictures from across it, which
  she sees herself. show_notes.py keeps it, and what it was written from.
- When watching stops (a break too), she then writes her notes on the show as a whole in her
  own conversation, never out loud (NOTES_REQUEST through on_notes), with the recaps in front
  of her. DIARY_AFTER_S later, unless they've carried on watching, she writes a diary entry
  on it there too (WATCH_DIARY on_diary), which points to her recaps. Starting the same title
  again gives her notes back to her with her first turn, and to the watcher.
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
room camera), how chatty she is, and whether the subtitles are read (subtitles).
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import logging
import os
import pathlib
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from aiohttp import web

from app import memory, show_notes
from app.pc_link import PC_LINK
from app.subtitles import SUBTITLES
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
LINES_PER_LOOK = 30            # subtitle lines the watcher gets with a picture (the newest since the one before)
SAME_LINE = 0.8                # this like one of the last few subtitle lines: the same line read again
STORY_EVERY = 20               # notes...
STORY_LINES = 80               # ...or subtitle lines since the story so far was last written: write it again
STORY_ITEMS = 400              # the most notes and lines it's written from at once
STORY_CHARS = 3000
TURN_ITEMS = 150               # notes and lines a turn of hers carries at most (before them: the story so far)
EARLIER_CHARS = 2000           # her notes from before, as the watcher gets them
MIN_NOTES_FOR_NOTES = 3        # watched less than this many pictures: no notes on the show
RECAP_PICTURES = 24            # pictures from across an episode that come with her recap request (~300 tokens each)
KEPT_PICTURES = 600            # pictures kept for the recaps at most (the oldest go first; ~40 kB each)
YOUNG_EPISODE_S = 180          # "next episode" this soon after one began: it's that one (the menu, the intro)
MIN_RECAP_S = 180              # less of an episode than this, with fewer than MIN_RECAP_LINES lines: no recap
MIN_RECAP_LINES = 12
RECAP_ITEMS = 1500             # notes and lines a recap request carries at most
EARLIER_RECAP_CHARS = 3000     # her recap of the episode before, with the request (for the names)
SAID_TURNS = 40                # what they said while it played, with the request (the newest turns)
SAID_CHARS = 300
CHATLOG_TAIL = 3_000_000       # bytes of the chat log looked through for that
RECAP_TIMEOUT_S = 300
DIARY_AFTER_S = 600            # her diary entry on it this long after a stop, unless they carry on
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
    "the title, the story so far, the notes so far, and the subtitles shown since the last "
    "picture (read off the TV, so a word may be wrong). Reply with JSON only:\n"
    "- seen: one short line (under 20 words) on what's on screen now. Be concrete: who, "
    "where, what's happening, and any on-screen text that matters. Use names from the story, "
    "notes and subtitles when it's clearly the same person.\n"
    "- moment: 0 nothing new; 1 a new scene or small change; 2 something a viewer might "
    "remark on (a striking image or line, a funny, tense or sad moment, an important new "
    "character); 3 a big moment (a twist, a death, a shock, a reveal, the end credits). Count "
    "what's said in the subtitles too.\n"
    "- why: a few words on what makes it a moment; empty when moment is 0.\n"
    "Describe only what the picture, notes and subtitles show. Don't guess at the plot. A "
    "picture that is dark, blurry or only shows a menu or an ad is moment 0, and seen says so.")

# The story so far, for the watcher and for her (see the module docstring).
STORY_PROMPT = (
    "You keep a running summary of a film or show for someone watching along. You get the "
    "summary so far and what has happened since: notes on what was on screen (one per "
    "picture) and the subtitles (read off the TV, so a word may be wrong). Reply with the new "
    "summary only, under 250 words: who's who (names, and how they're connected), what has "
    "happened so far, and what's going on now. Only what the notes and subtitles show: never "
    "add what you may know about this film or show from elsewhere, so nothing is given away.")

# Her recap of one episode (or a film, or the part they watched): asked outside her
# conversation (claude_brain.ask_aside), with everything from it and pictures she sees herself.
RECAP_REQUEST = (
    "(Not said by Espen, and never said aloud: this is for your memory. You watched {part} of {what} "
    "with Espen, {when}. Below is everything from it, with times into it (minutes:seconds): the "
    "subtitles, read off the screen, in quotes (a word may be wrong); short notes on the picture by "
    "the helper who watches along, marked [on screen] (the helper can be wrong, especially about who "
    "is who); what you and Espen said while it played, if anything; and {pictures} from across it, so "
    "you can see it yourself. Trust the subtitles for names and what was said, and your own eyes over "
    "the helper's notes.\n"
    "Write your recap of it for yourself, so that weeks from now you can remember it and talk about "
    "it with Espen:\n"
    "- what happens, in order, with the time at the key moments;\n"
    "- who's who: the characters in it, by name where the subtitles give one, and how they're "
    "connected;\n"
    "- how it ends, or where you stopped if you didn't see the end;\n"
    "- in a line or two, what you made of it, and how Espen took it if you know.\n"
    "Be thorough rather than short: up to about 700 words. Only what you saw in it: don't add what "
    "you may know about it from elsewhere. If you can tell its episode number, give it. Answer only "
    "by using save_recap.)")
RECAP_TOOL = {
    "name": "save_recap",
    "description": "Save your recap of what you watched, for your memory.",
    "input_schema": {
        "type": "object",
        "properties": {
            "recap": {"type": "string", "description": "Your recap, as asked."},
            "episode": {"type": "integer", "description": "Its episode number, if you can tell. Leave it out if not."},
        },
        "required": ["recap"],
    },
}

# Her notes on the show as a whole when watching stops: asked in her own conversation, never said aloud.
NOTES_REQUEST = (
    "(Not said by the user, and not said aloud: you've stopped watching {what} with Espen, for "
    "now.{recaps} Now write your notes on it as a whole, for yourself, so you can pick it up next "
    "time, even weeks from now: who's who, the story so far in short, where you stopped (which "
    "episode, and how far into it), and what you and Espen think of it.{earlier} Up to 400 words. "
    "Start with a line \"Title: \" and its title{unsure}. If there's nothing worth keeping, reply "
    "only: nothing.)")

# Her diary entry on watching, in her own conversation, never said aloud.
WATCH_DIARY_REQUEST = (
    "(Not said by Espen, and never said aloud: you watched {what} with Espen, {span}{watched}. "
    "Write a diary entry about it for yourself: a few sentences in your own voice, on what you "
    "watched, the gist of what happened in it, and how it was watching it with him. Your full "
    "recaps are saved with your notes on it, and you can read them any time (watch_together, "
    "notes). If it isn't worth a diary entry, answer only: nothing. Don't use any tools.)")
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


@dataclass
class Line:
    at_s: float     # seconds into watching
    text: str       # a subtitle, as read off the TV


@dataclass
class Episode:
    start_s: float                     # seconds into watching when it began
    number: int | None = None          # its episode number, when she knows it
    end_s: float | None = None         # when the next one began (None: still on)
    began: datetime | None = None      # the time of day it began...
    ended: datetime | None = None      # ...and it ended or they stopped (for what they said meanwhile)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])   # (show_notes.py's, once it's saved)
    recapped: tuple = (0, 0, 0)        # its notes, lines and pictures when its recap was last written
    recap: str = ""                    # that recap (for her notes on the show)


def clock(seconds: float) -> str:
    seconds = int(seconds)
    h, m, s = seconds // 3600, seconds // 60 % 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class WatchMode:
    def __init__(self) -> None:
        self.settings = {"where": "tv", "corners": None, "chattiness": "normal",
                         "tv_camera": None, "room_view": None, "room_corners": None, "subtitles": True}
        self._load()
        self.on = False
        self.where = self.settings["where"]
        self.source = ""            # where the pictures come from now: "room" (watch_room.py) or "pc" (LolaPC)
        self.title = ""
        self.started = 0.0          # time.monotonic()
        self.notes: list[Note] = []
        self.lines: list[Line] = []    # the subtitles read so far (subtitles.py)
        self.story = ""                # the story so far, as the watcher keeps it (STORY_PROMPT)
        self.earlier: dict | None = None   # her notes on this title from before (show_notes.py)
        self.pictures = 0
        self.remarks = 0
        self.dark = False           # LolaPC says the picture is black (TV off?)
        self._paused_at = 0.0       # when it was stopped, if it can be carried on (time.monotonic(), 0: no)
        self._watched_s = 0.0       # ...and how far into watching that was
        self._heard_pc = 0.0
        self._newest: deque[tuple[float, bytes]] = deque(maxlen=NEWEST_PICTURES)
        self._told = 0              # notes her conversation has had
        self._told_lines = 0        # ... and subtitle lines
        self._gave_notes = False    # ... and whether it has had her notes on this title from before
        self._lines_to_watcher = 0  # subtitle lines the watcher has had
        self._story_upto = (0, 0)   # the notes and lines the story so far covers
        self._storying: asyncio.Task | None = None
        self._noted_upto = (0, 0)   # the notes and lines when she last wrote her notes on the show
        self._film = 0              # counts films started (a story written for the last one is dropped)
        self._shown_at = -1.0       # the newest picture she's had (seconds into watching)
        self._asked_at = 0.0        # when she last got a turn to remark (time.monotonic())
        self._wait_s = 0.0          # ...and how long until the next one may come
        self._remarking = False
        self._pending: tuple[float, bytes] | None = None
        self._looking: asyncio.Task | None = None
        self._minder: asyncio.Task | None = None
        self._used = {"looks": 0, "story": 0, "input": 0, "output": 0}
        self.episodes: list[Episode] = []   # this film's episodes so far (one for a film)
        self._kept: list[tuple[float, bytes]] = []   # pictures for the recaps (seconds into watching, JPEG)
        self._recapping: dict[str, asyncio.Task] = {}   # recaps being written, by episode id
        self._stops = 0             # counts stops (her diary entry waits to see if they carry on)
        self._diary_from = 0        # the first episode not in a diary entry yet
        self._client = None
        self._structured = True     # the watcher answers in checked JSON (output_config.format)
        # Set by websocket_handler: give her a turn to remark → "ok…", "quiet", "busy"…
        self.on_remark: Callable[[str], Awaitable[str]] | None = None
        # Set by websocket_handler: ask her for her notes on the show (not said aloud) → her reply, or None.
        self.on_notes: Callable[[str], Awaitable[str | None]] | None = None
        # Set by websocket_handler: ask her for a diary entry on watching (not said aloud) → her reply, or None.
        self.on_diary: Callable[[str], Awaitable[str | None]] | None = None
        # Her recap requests (tests set a stand-in): claude_brain.ask_aside(content, tool, ...).
        self.aside: Callable[..., Awaitable[tuple[dict, dict]]] | None = None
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
        if isinstance(saved.get("subtitles"), bool):
            self.settings["subtitles"] = saved["subtitles"]

    def _save(self) -> None:
        try:
            SETTINGS_FILE.write_text(json.dumps(self.settings), encoding="utf-8")
        except OSError as e:
            logger.warning(f"🎬 couldn't save the watch settings: {e!r}")

    def change(self, chattiness: str | None = None, corners=None, whole: bool = False, tv_camera: str | None = None,
               room_corners=None, room_whole: bool = False, room_view=None, subtitles: bool | None = None) -> None:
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
        if subtitles is not None:
            self.settings["subtitles"] = bool(subtitles)
            if self.on and self.source == "room":
                ROOM_TV.subtitles(self)
        self._save()

    def shift_room_view(self, degrees: float) -> None:
        """The room camera was turned where it stands (eyes.py's shift): the TV is this many
        degrees further right of it now."""
        view = self.settings.get("room_view")
        if view:
            self.change(room_view=[round(view[0] + degrees, 1), view[1]])

    def camera(self) -> str:
        """What watches the TV: "room" (the room camera) unless it isn't set up or he picked the webcam."""
        if self.settings.get("tv_camera") == "webcam" or not ROOM_TV.usable:
            return "webcam"
        return "room"

    def _source_for(self, where: str) -> str:
        return "room" if where == "tv" and self.camera() == "room" else "pc"

    # ---------- starting and stopping ----------

    async def start(self, where: str | None = None, title: str | None = None,
                    episode: int | None = None) -> tuple[bool, str]:
        """Start watching (or carry on after a break), or change the title or place while
        watching. episode: which episode it is (carrying on with another one: it starts now).
        Returns (ok, what to say)."""
        where = where if where in PLACES else self.settings["where"]
        title = title.strip()[:120] if title is not None else None
        if self.on and title is not None and title.casefold() != self.title.casefold():
            self.title = title
            self._find_notes()
        source = self._source_for(where)
        if self.on and where == self.where and source == self.source:
            said = f"Watching {self._what()}."
            if episode is not None and self.episodes and episode != self.episodes[-1].number:
                said += " " + await self.mark_episode(episode, starts_now=True)
            await self._changed()
            return True, said
        from app.claude_brain import DIRECT   # (here: claude_brain imports this module)
        if not await DIRECT.wanted():
            return False, "Watching needs her direct brain (input_boolean.lola_direct_brain), and it's off."
        if source == "room":
            if self.settings["room_view"] is None and ROOM_TV.eyes.turning is not None:
                return False, ("The room camera doesn't know where the TV is yet. On the camera page (Lola → Camera), "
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
        said = ""
        if starting:
            if resume:   # after a break: same notes and counts, the clock goes on from where it stopped
                self.title = title or self.title
                self.started = time.monotonic() - self._watched_s
                if not self.episodes:
                    self.episodes = [Episode(0.0, episode, began=memory.now())]
                elif self.episodes[-1].ended is not None:
                    self.episodes[-1].ended = None   # (it goes on)
            else:
                self.title = title or ""
                self.started = time.monotonic()
                self.notes, self.pictures, self.remarks = [], 0, 0
                self.lines, self.story, self.earlier = [], "", None
                self._told, self._told_lines, self._shown_at, self._gave_notes = 0, 0, -1.0, False
                self._lines_to_watcher, self._story_upto, self._noted_upto = 0, (0, 0), (0, 0)
                self._film += 1
                self._used = {"looks": 0, "story": 0, "input": 0, "output": 0}
                self.episodes = [Episode(0.0, episode if episode and episode > 0 else None, began=memory.now())]
                self._kept, self._diary_from = [], 0
            self._find_notes()
            self.dark, self._paused_at = False, 0.0
            self._newest.clear()
            self._asked_at, self._wait_s = time.monotonic(), FIRST_REMARK_S
            self._minder = asyncio.create_task(self._mind())
            if resume and episode is not None and episode != self.episodes[-1].number:
                said = " " + await self.mark_episode(episode, starts_now=True)
        logger.info(f"🎬 {'carrying on' if resume else 'watching'} "
                    + ("the TV (room camera)" if source == "room" else "the TV (webcam)" if where == "tv" else "his PC screen")
                    + (" (with a title)" if self.title else "") + f", {self.settings['chattiness']}"
                    + (f", {clock(self._watched_s)} in, {len(self.notes)} notes kept" if resume else "")
                    + (f", episode {self.episodes[-1].number}" if self.episodes and self.episodes[-1].number else "")
                    + (", with her notes on it from before" if self.earlier else ""))
        await self._changed()
        if resume:
            return True, (f"Carrying on with {self._what()}, {clock(self._watched_s)} in. The notes from "
                          "before the break are kept." + said)
        return True, (f"Watching {self._what()}. Pictures come every so often, with notes on what's been on "
                      "screen. When Espen says the next episode starts, mark it (watch_together, episode).")

    # ---------- episodes ----------

    def _now_s(self) -> float:
        """Seconds into watching (where it stopped, when it's stopped)."""
        return time.monotonic() - self.started if self.on else self._watched_s

    def _name(self, episode: Episode) -> str:
        if episode.number is not None:
            return f"episode {episode.number}"
        if len(self.episodes) == 1:
            return "what you're watching" if self.on else "what you watched"
        return f"part {self.episodes.index(episode) + 1}" if episode in self.episodes else "that part"

    async def mark_episode(self, number: int | None = None, starts_now: bool = True) -> str:
        """Espen says the next episode starts (starts_now), or which episode this is. The one
        that ended gets her recap (in the background, while they watch on). Returns what to say."""
        if not self.episodes:
            return "You're not watching anything."
        if number is not None and not 0 < number < 100000:
            number = None
        current = self.episodes[-1]
        if starts_now and not self.on:
            return ("You're not watching right now. To carry on with the next episode, start again "
                    "with its number.")
        at = self._now_s()
        if not starts_now or at - current.start_s < YOUNG_EPISODE_S:
            if number is not None:
                current.number = number
            logger.info(f"🎬 this is {self._name(current)}")
            await self._changed()
            if starts_now and number is None:
                return f"Noted. It only just began ({clock(at - current.start_s)} in), so it's still {self._name(current)}."
            return f"Noted: this is {self._name(current)}."
        current.end_s, current.ended = at, memory.now()
        self._recap_later(current)
        follows = number if number is not None else current.number + 1 if current.number is not None else None
        new = Episode(at, follows, began=memory.now())
        self.episodes.append(new)
        logger.info(f"🎬 {self._name(new)} starts, {clock(at)} in ({len(self.episodes)} so far)")
        await self._changed()
        return (f"Noted: {self._name(new)} starts now. Your recap of {self._name(current)} is being written "
                "quietly, and kept with your notes on it.")

    def _find_notes(self) -> None:
        """Her notes on this title from before (show_notes.py), if she has some."""
        found = show_notes.find(self.title) if self.title else None
        if (found or {}).get("id") != (self.earlier or {}).get("id"):
            self._gave_notes = False
        self.earlier = found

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
                    f"{self.pictures} pictures, {u['looks']} looked at, {len(self.lines)} subtitle line(s), "
                    f"story so far written {u['story']} time(s) (input {u['input']}, output {u['output']} "
                    f"tokens), {self.remarks} remark(s), {len(self.episodes)} episode(s)")
        self._stops += 1
        if self.episodes:
            self.episodes[-1].ended = memory.now()
            self._recap_later(self.episodes[-1])
        asyncio.create_task(self._after_stop(self._film, self._stops))
        await self._changed()

    async def _after_stop(self, film: int, stops: int) -> None:
        """After a stop: once the recaps are written, her notes on the show as a whole; a while
        later, unless they've carried on, her diary entry on it."""
        title, episodes, first = self.title, self.episodes, self._diary_from
        for task in list(self._recapping.values()):
            await asyncio.gather(task, return_exceptions=True)
        if (film == self._film and stops == self._stops and self.on_notes is not None
                and len(self.notes) >= MIN_NOTES_FOR_NOTES
                and (len(self.notes), len(self.lines)) != self._noted_upto):
            await self._write_notes()
        await asyncio.sleep(DIARY_AFTER_S)
        if film == self._film and (stops != self._stops or self.on):
            return   # (they carried on: the next stop writes it)
        await self._write_diary(self.title if film == self._film else title, episodes, first, film)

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
        self._kept.append((at_s, jpeg))
        if len(self._kept) > KEPT_PICTURES:
            del self._kept[:len(self._kept) - KEPT_PICTURES]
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
                self._maybe_story()
                await self._changed()
            if self._pending is None:
                return
            (at_s, jpeg), self._pending = self._pending, None

    # ---------- subtitles (subtitles.py) ----------

    def heard_line(self, at_s: float, text: str) -> bool:
        """A subtitle read off the TV. False: not watching, or it's a line already had (read again)."""
        if not self.on:
            return False
        key = text.casefold()
        for line in self.lines[-4:]:
            if difflib.SequenceMatcher(None, key, line.text.casefold()).ratio() >= SAME_LINE:
                return False
        self.lines.append(Line(at_s, text))
        self._maybe_story()
        return True

    def reader_model(self) -> str:
        """The model that reads the subtitles: the watcher's."""
        return WATCHER_MODEL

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
        if self.earlier and self.earlier.get("notes"):
            head += ("\nFrom the times they watched it before (a viewer's own notes; for the names):\n"
                     + self.earlier["notes"][:EARLIER_CHARS])
        if self.story:
            head += "\nThe story so far:\n" + self.story
        recent = self.notes[-NOTES_PER_LOOK:]
        if recent:
            head += "\nNotes so far, oldest first:\n" + "\n".join(f"{clock(n.at_s)} {n.seen}" for n in recent)
        lines_upto = len(self.lines)
        lines = self.lines[self._lines_to_watcher:lines_upto][-LINES_PER_LOOK:]
        if lines:
            head += ("\nSubtitles since the last picture, oldest first (read off the TV, so a word may be wrong):\n"
                     + "\n".join(f'{clock(line.at_s)} "{line.text}"' for line in lines))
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
        self._lines_to_watcher = max(self._lines_to_watcher, lines_upto)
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

    # ---------- the story so far ----------

    def _maybe_story(self) -> None:
        if (len(self.notes) - self._story_upto[0] < STORY_EVERY
                and len(self.lines) - self._story_upto[1] < STORY_LINES):
            return
        if self._storying is not None and not self._storying.done():
            return
        self._storying = asyncio.create_task(self._write_story())

    def _items(self, notes_from: int, lines_from: int) -> list[str]:
        """The notes and subtitle lines from these on, together, oldest first."""
        items = [(n.at_s, 0, f"{clock(n.at_s)} [on screen] {n.seen}") for n in self.notes[notes_from:]]
        items += [(line.at_s, 1, f'{clock(line.at_s)} "{line.text}"') for line in self.lines[lines_from:]]
        return [text for _, _, text in sorted(items, key=lambda item: item[:2])]

    async def _write_story(self) -> None:
        film, upto = self._film, (len(self.notes), len(self.lines))
        items = self._items(*self._story_upto)[-STORY_ITEMS:]
        text = (f"Title: {self.title or 'not known'}.\nThe summary so far:\n{self.story or '(none yet: this is the start)'}"
                "\n\nSince then, oldest first ([on screen] is a note on a picture; lines in quotes are subtitles):\n"
                + "\n".join(items))
        request = {"model": WATCHER_MODEL, "max_tokens": 800, "system": STORY_PROMPT,
                   "thinking": {"type": "disabled"}, "messages": [{"role": "user", "content": text}]}
        try:
            message = await self._anthropic().messages.create(**request)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"🎬 the story so far failed: {e!r}")
            return
        self._used["story"] += 1
        self._used["input"] += message.usage.input_tokens or 0
        self._used["output"] += message.usage.output_tokens or 0
        story = "".join(b.text for b in message.content if b.type == "text").strip()
        if story and film == self._film:
            self.story, self._story_upto = story[:STORY_CHARS], upto

    # ---------- her recap of each episode (show_notes.py) ----------

    def _snapshot(self, ep: Episode):
        """An episode's notes, lines and pictures so far, and where it ends (seconds into watching)."""
        end = ep.end_s if ep.end_s is not None else self._now_s() + 1
        notes = [n for n in self.notes if ep.start_s <= n.at_s < end]
        lines = [line for line in self.lines if ep.start_s <= line.at_s < end]
        pictures = [(at, jpeg) for at, jpeg in self._kept if ep.start_s <= at < end]
        return notes, lines, pictures, end

    def _recap_later(self, ep: Episode) -> None:
        """Her recap of this episode, in the background (after one already being written for it)."""
        notes, lines, pictures, end = self._snapshot(ep)
        if (len(notes), len(lines), len(pictures)) == ep.recapped:
            return
        if end - ep.start_s < MIN_RECAP_S and len(lines) < MIN_RECAP_LINES:
            logger.info(f"🎬 too little of {self._name(ep)} for a recap ({clock(end - ep.start_s)}, "
                        f"{len(lines)} line(s))")
            return
        index = self.episodes.index(ep) if ep in self.episodes else 0
        job = {"film": self._film, "title": self.title, "show": (self.earlier or {}).get("id"),
               "notes_before": (self.earlier or {}).get("notes") or "", "what": self._what(),
               "name": self._name(ep), "previous": self.episodes[index - 1] if index else None,
               "earlier_same": self._earlier_recap(ep)}
        before = self._recapping.get(id(ep))
        self._recapping[id(ep)] = asyncio.create_task(self._recap(ep, before, notes, lines, pictures, end, job))

    def _earlier_recap(self, ep: Episode) -> dict | None:
        """Her recap of this same episode from another day (they stopped halfway, say), if she has one."""
        if ep.number is None or not self.earlier:
            return None
        return next((e for e in self.earlier.get("episodes") or []
                     if e.get("number") == ep.number and e.get("recap") and e.get("id") != ep.id), None)

    async def _recap(self, ep: Episode, before: asyncio.Task | None, notes, lines, pictures, end, job) -> None:
        if before is not None:
            await asyncio.gather(before, return_exceptions=True)
        try:
            await self._write_recap(ep, notes, lines, pictures, end, job)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"🎬 her recap of {job['name']} failed: {e!r}")
        finally:
            if self._recapping.get(id(ep)) is asyncio.current_task():
                del self._recapping[id(ep)]
            self._prune()

    async def _write_recap(self, ep: Episode, notes, lines, pictures, end, job) -> None:
        chosen = _spread(pictures, RECAP_PICTURES)
        content = self._recap_content(ep, notes, lines, chosen, job)
        ask = self.aside
        if ask is None:
            from app.claude_brain import ask_aside as ask   # (claude_brain imports this module)
        answer, used = await ask(content, RECAP_TOOL, max_tokens=16000, timeout_s=RECAP_TIMEOUT_S)
        recap = re.sub(r"\[[^\]\n]{0,300}\][ \t]*", "", memory.take_memory_tags(str(answer.get("recap") or ""))).strip()
        if not recap or memory.NOTHING.match(recap):
            logger.info(f"🎬 no recap of {job['name']}: she found nothing to keep")
            return
        number = answer.get("episode")
        if ep.number is None and isinstance(number, int) and not isinstance(number, bool) and 0 < number < 100000:
            ep.number = number
        now = memory.now()
        title = job["title"] or (self.title if job["film"] == self._film else "") or f"Untitled, {now.day} {now:%b}"
        minutes = round((end - ep.start_s) / 60)
        material = {"lines": [[round(line.at_s - ep.start_s), line.text] for line in lines],
                    "notes": [[round(n.at_s - ep.start_s), n.seen] for n in notes]}
        show, saved = show_notes.save_episode(title, job["show"], ep.id, ep.number, recap, minutes, material,
                                              merge=job["earlier_same"] is not None)
        ep.id, ep.recap, ep.recapped = saved["id"], recap, (len(notes), len(lines), len(pictures))
        if job["film"] == self._film and self.earlier is None:
            self.earlier = show   # (the show is known now: the next recaps and her notes go with it)
        logger.info(f"🎬 her recap of {self._name(ep)} written from {len(chosen)} picture(s), {len(lines)} "
                    f"line(s) and {len(notes)} note(s) on the picture ({minutes} min): input {used.get('input', 0)} "
                    f"(+{used.get('cache_read', 0)} cached, +{used.get('cache_write', 0)} written), "
                    f"output {used.get('output', 0)} tokens")
        await self._changed()

    def _recap_content(self, ep: Episode, notes, lines, pictures, job) -> list[dict]:
        """Her recap request: the ask, what she wrote before, what they said, everything from the
        episode with times into it, then its pictures."""
        began = ep.began or memory.now()
        parts = [RECAP_REQUEST.format(
            part=f"episode {ep.number}" if ep.number is not None else "the part below",
            what=job["what"], when=memory.when(began),
            pictures=f"{len(pictures)} picture{'s' if len(pictures) != 1 else ''}" if pictures else "no pictures")]
        if job["notes_before"]:
            parts.append("Your notes on it from before (for the names):\n" + _clip(job["notes_before"], EARLIER_CHARS))
        previous = job["previous"]
        if previous is not None and previous.recap:
            parts.append(f"Your recap of {self._name(previous)}, the one before:\n"
                         + _clip(previous.recap, EARLIER_RECAP_CHARS))
        same = job["earlier_same"]
        if same:
            parts.append(f"You'd seen part of it before ({memory._short_date(same.get('watched'))}), and recapped that "
                         "part then. Take it in, so this recap covers all of it:\n" + same["recap"])
        said = self._said(ep.began, ep.ended or memory.now())
        if said:
            parts.append("What you and Espen said while it played, oldest first:\n" + "\n".join(said))
        items = _episode_items(notes, lines, ep.start_s)
        if len(items) > RECAP_ITEMS:
            items = _spread(items, RECAP_ITEMS)
        parts.append("Everything from it, oldest first ([on screen] is the helper's note on a picture; lines in "
                     "quotes are the subtitles):\n" + ("\n".join(items) if items else "(nothing was noted)"))
        content = [{"type": "text", "text": "\n\n".join(parts)}]
        for at, jpeg in pictures:
            content.append({"type": "text", "text": f"Picture at {clock(at - ep.start_s)}:"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.b64encode(jpeg).decode("ascii")}})
        content.append({"type": "text", "text": "That's all of it. Answer by using save_recap."})
        return content

    def _said(self, began: datetime | None, ended: datetime) -> list[str]:
        """What Espen and she said between these times (the chat log), oldest first."""
        if began is None:
            return []
        try:
            with memory.CHATLOG_FILE.open("rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - CHATLOG_TAIL))
                raw = f.read()
        except OSError:
            return []
        lo, hi, said = began - timedelta(minutes=1), ended + timedelta(minutes=1), []
        for row in raw.decode("utf-8", "ignore").splitlines():
            try:
                turn = json.loads(row)
            except ValueError:
                continue
            if not isinstance(turn, dict) or turn.get("kind") not in ("speech", "typed", "watch"):
                continue
            at = memory._parse(turn.get("at"))
            if at is None or not lo <= at <= hi:
                continue
            heard = " ".join(memory.ANY_TAG.sub("", str(turn.get("heard") or "")).split())
            reply = " ".join(memory.ANY_TAG.sub("", str(turn.get("reply") or "")).split())
            if heard:
                said.append(f"Espen: {_clip(heard, SAID_CHARS)}")
            if reply:
                said.append(f"You: {_clip(reply, SAID_CHARS)}")
        return said[-SAID_TURNS:]

    def _prune(self) -> None:
        """Pictures only an episode with its recap written needed go."""
        waiting = [e.start_s for e in self.episodes if e.end_s is None or not e.recap or id(e) in self._recapping]
        keep_from = min(waiting, default=None)
        self._kept = [p for p in self._kept if keep_from is not None and p[0] >= keep_from]

    # ---------- her notes on the show as a whole, and her diary entry on it ----------

    async def _write_notes(self) -> None:
        """After a stop: she writes her notes on the show in her own conversation, never out loud."""
        film, upto, earlier = self._film, (len(self.notes), len(self.lines)), self.earlier
        film_name = f'"{self.title}"' if self.title else "a film or show"
        recapped = [e for e in self.episodes if e.recap]
        request = NOTES_REQUEST.format(
            what=film_name,
            recaps=" Your recap of each episode is saved already; they're below." if recapped else "",
            earlier=(" Your notes from before are below: rewrite them to take in today, and keep what still "
                     "matters." if earlier and earlier.get("notes") else ""),
            unsure="" if self.title else " (Espen may have said what it is; write unknown if you don't know)")
        parts = [request]
        if earlier and earlier.get("notes"):
            parts.append(f"Your notes from before ({show_notes.date(earlier)}):\n{earlier['notes']}")
        if recapped:
            each = max(1500, 12000 // len(recapped))
            parts.append("Your recaps of what you watched this time:\n\n" + "\n\n".join(
                f"{self._name(e).capitalize()}:\n{_clip(e.recap, each)}" for e in recapped))
        else:   # (no recap came: what the helper noted)
            if self.story:
                parts.append(f"The story so far, as the helper who watches with you has it:\n{self.story}")
            new = self._items(self._told, self._told_lines)[-TURN_ITEMS:]
            if new:
                parts.append("Since you were last told, oldest first ([on screen] is a note on a picture; lines in "
                             "quotes are the subtitles, read off the TV):\n" + "\n".join(new))
        try:
            reply = await self.on_notes("\n\n".join(parts))
        except Exception as e:
            logger.warning(f"🎬 her notes on the show failed: {e!r}")
            return
        if reply is None or film != self._film:
            return
        said_title, notes = _parse_notes(reply)
        self._noted_upto = upto
        if not notes:
            logger.info("🎬 no notes on the show this time")
            return
        if not self.title and said_title:
            self.title = said_title
        now = memory.now()
        title = self.title or f"Untitled, {now.day} {now:%b}"
        self.earlier = show_notes.save(title, notes, (self.earlier or {}).get("id"))
        self.told((upto[0], upto[1], self._shown_at, True))   # (she wrote them, with all of it in front of her)
        await self._changed()

    async def _write_diary(self, title: str, episodes: list[Episode], first: int, film: int) -> None:
        """Her diary entry on what they watched since the last one (in her conversation, never aloud)."""
        watched = episodes[first:]
        if self.on_diary is None or not watched:
            return
        began, ended = watched[0].began or memory.now(), watched[-1].ended or memory.now()
        which = _which(watched)
        film_name = f'"{title}"' if title else "a film or show"
        request = WATCH_DIARY_REQUEST.format(what=film_name, span=f"{memory.when(began)}, {began:%H:%M}–{ended:%H:%M}",
                                             watched=f" ({which})" if which else "")
        try:
            reply = await self.on_diary(request)
        except Exception as e:
            logger.warning(f"🎬 her diary entry on watching failed: {e!r}")
            return
        if reply is None:
            return
        if film == self._film:
            self._diary_from = len(episodes)
        entry = " ".join(memory.ANY_TAG.sub("", memory.take_memory_tags(reply)).split())
        if not entry or memory.NOTHING.match(entry):
            logger.info("🎬 no diary entry on watching")
            return
        recapped = [e for e in watched if e.recap]
        if recapped:
            what = _which(recapped)
            entry += (f" (My recap{'s' if len(recapped) > 1 else ''}{' of ' + what if what else ''} "
                      f"{'are' if len(recapped) > 1 else 'is'} kept with my notes on {title or 'it'}.)")
        memory.add_diary(entry)

    # ---------- what her turns get while watching (claude_brain.py) ----------

    def for_turn(self) -> tuple[str, list[bytes], tuple]:
        """(a note on the film, its newest pictures, a mark for told()) for her next turn: the
        notes, subtitles and pictures she hasn't had yet (and her notes on the show from before,
        the first time). Nothing when not watching."""
        if not self.on:
            return "", [], (self._told, self._told_lines, self._shown_at, self._gave_notes)
        items = self._items(self._told, self._told_lines)
        skipped = max(0, len(items) - TURN_ITEMS)
        items = items[skipped:]
        pictures = [(at, jpeg) for at, jpeg in self._newest if at > self._shown_at]
        now_s = time.monotonic() - self.started
        where_in = f"{clock(now_s)} in"
        current = self.episodes[-1] if self.episodes else None
        if current is not None and (current.number is not None or len(self.episodes) > 1):
            where_in = f"{self._name(current)}, {clock(now_s - current.start_s)} into it"
        text = f"(Watching {self._what()} with Espen, {where_in}."
        give_notes = bool(self.earlier and self.earlier.get("notes")) and not self._gave_notes
        if give_notes:
            text += (f"\nYour own notes on it, from the last time you watched it ({show_notes.date(self.earlier)}):\n"
                     f"{self.earlier['notes']}\n")
        if skipped and self.story:
            text += f"\nThe story so far, as the helper who watches with you has it:\n{self.story}\n"
        if items:
            if skipped:
                text += " The latest of what's been on screen,"
            elif self._told or self._told_lines:
                text += " What's been on screen since you were last told,"
            else:
                text += " What's been on screen so far,"
            text += " oldest first ([on screen] is a note on a picture"
            if self._told_lines < len(self.lines):
                text += "; lines in quotes are the subtitles, read off the TV, so a word may be wrong"
            text += "):" + "".join(f"\n{item}" for item in items)
        if pictures:
            text += f"\nThe newest picture{'s' if len(pictures) > 1 else ''} from it, at " + \
                    ", ".join(clock(at) for at, _ in pictures) + ", are in front of you.)"
        else:
            text += ")"
        mark = (len(self.notes), len(self.lines), pictures[-1][0] if pictures else self._shown_at,
                self._gave_notes or give_notes)
        return text, [jpeg for _, jpeg in pictures], mark

    def told(self, mark: tuple) -> None:
        """Her turn with for_turn()'s note went through."""
        notes, lines, shown_at, gave_notes = mark
        self._told, self._told_lines = max(self._told, notes), max(self._told_lines, lines)
        self._shown_at = max(self._shown_at, shown_at)
        self._gave_notes = self._gave_notes or gave_notes

    def new_conversation(self) -> None:
        """Her conversation started over: she gets the notes again (and the story so far, when it's long)."""
        self._told, self._told_lines, self._shown_at, self._gave_notes = 0, 0, -1.0, False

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
            "lines": len(self.lines), "subtitles": self.settings["subtitles"],
            "reading": SUBTITLES.running, "her_notes": bool(self.earlier),
            "episode": self._name(self.episodes[-1]) if self.episodes else "",
            "episode_seconds": int(self._now_s() - self.episodes[-1].start_s) if self.episodes else 0,
            "episodes": len(self.episodes), "recaps": sum(1 for e in self.episodes if e.recap),
            "recapping": bool(self._recapping),
            "last_note": self.notes[-1].seen if self.notes else "",
            # stopped a while ago and can be carried on: how far in, and the title
            "paused": {"seconds": int(self._watched_s), "title": self.title} if paused else None,
        }

    def newest_picture(self) -> bytes | None:
        return self._newest[-1][1] if self._newest else None


def _spread(things: list, most: int) -> list:
    """At most this many of them, spread evenly from the first to the last."""
    if len(things) <= most:
        return list(things)
    if most <= 1:
        return list(things[-1:])
    step = (len(things) - 1) / (most - 1)
    return [things[round(i * step)] for i in range(most)]


def _clip(text: str, chars: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= chars else text[:chars].rsplit(" ", 1)[0] + " …"


def _episode_items(notes: list[Note], lines: list[Line], start_s: float) -> list[str]:
    """An episode's notes and subtitle lines together, oldest first, timed from its start."""
    items = [(n.at_s, 0, f"{clock(n.at_s - start_s)} [on screen] {n.seen}") for n in notes]
    items += [(line.at_s, 1, f'{clock(line.at_s - start_s)} "{line.text}"') for line in lines]
    return [text for _, _, text in sorted(items, key=lambda item: item[:2])]


def _which(episodes: list[Episode]) -> str:
    """"episodes 3–5", "episode 4" or "episodes 2, 4 and 7"; "" when some have no number."""
    numbers = sorted({e.number for e in episodes if e.number is not None})
    if not numbers or len(numbers) < len(episodes):
        return ""
    if len(numbers) == 1:
        return f"episode {numbers[0]}"
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"episodes {numbers[0]}–{numbers[-1]}"
    return "episodes " + ", ".join(map(str, numbers[:-1])) + f" and {numbers[-1]}"


def _parse_notes(reply: str) -> tuple[str, str]:
    """Her notes on a show: (the title on their first line, if she wrote one; the notes).
    ("", "") when she said there was nothing worth keeping."""
    text = memory.take_memory_tags(reply)   # (a [remember: ...] in them is kept as a note of hers)
    text = re.sub(r"\[[^\]\n]{0,300}\][ \t]*", "", text).strip()   # (and other [tags] go, as in her diary)
    if not text or memory.NOTHING.match(text):
        return "", ""
    first, _, rest = text.partition("\n")
    said = re.match(r"^[\s*_#]*title[\s*_]*:[\s*_]*(.+?)[\s*_]*$", first, re.I)
    if not said:
        return "", text
    title = said.group(1).strip().strip("\"'").strip()
    if title.casefold().rstrip(".") in ("unknown", "not known", "?", "none"):
        title = ""
    return title, rest.strip()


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
