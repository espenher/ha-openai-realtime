"""Lola's eyes: the camera in Espen's living room (one that turns), hers to look through.

How she sees
- In active mode her eyes are open. Each of her turns comes with a small picture of what's
  in front of her (GLIMPSE_WIDTH wide, about 300 tokens), or, when nothing has changed since
  her last one, a line saying so (for_turn). When something is moving in it, two smaller
  pictures from BEFORE_S seconds earlier come first (_before), so she sees what's going on
  rather than one still. Her plain looks and looks of her own get them too.
- Looks of her own, between turns in active mode (on_look), never in the first FIRST_LOOK_S:
  when something happens in view (the camera sees a person, or the picture changes a lot)
  and she hasn't had the view for the gap (lola_eyes_gap_minutes); and, when it's quiet,
  every wander_minutes or so (camera page) a look somewhere else in the room: a place she
  hasn't looked at for a while, never a wall.
  Each starts with a quiet glance (on_glance: her, through claude_brain.ask_aside, never
  spoken): she names a square she'd like to see properly, or nothing. The camera turns to
  put it in the middle, and only then does she get her turn, with that view and a sharp
  close-up of its middle, and may say something or nothing. When nothing caught her eye,
  there's no turn at all.
- She keeps Espen in view (keep_in_view, on the camera page). The add-on remembers where
  the camera pointed when its person sensor last noticed somebody (person_seen). When he
  starts talking in active mode (he_talks), the camera sees nobody and points elsewhere,
  it turns back there at once, so the picture with her turn has him in it. After a look of
  her own elsewhere it turns back after BACK_AFTER_S. A turn she chose with her tool is
  left alone for HOLD_S (he may have asked for it). When that spot is out of view, her
  pictures say where somebody was last noticed.
- With her eyes tool (claude_brain.py) she looks, zooms in (a sharp close-up cut from the
  camera's full picture), turns the camera, sweeps the whole room into one picture, and
  saves named views to turn back to (use). Outside active mode that's all there is: she
  uses it when Espen asks, or when seeing helps with what he asked.
- Turning is hers to do, without asking (TOOL says so). A deliberate look goes look, turn
  to what matters, look again: a plain look's answer tells her to (GLANCE), unless it's in
  the middle already. While she's just talking she writes "[eyes C3]" in her reply and the
  camera drifts there as she speaks, without anybody waiting (drift; eyes_drift.py). In
  active mode she then gets a second look at it, once it's there and she's done talking
  (_second_look), and may add something or nothing.
- Her pictures have letters along the top and numbers down the side (COLUMNS x ROWS
  squares), so she can point: "zoom C3", "turn H2" (centre that square).
- When she zooms in on something off the middle, the camera then turns to put it in the
  middle (in the background: her answer doesn't wait for the motor), as eyes follow what
  they look at. Squares she names always mean the last whole picture she was given, so
  they're shifted by however far the camera has turned since (_now_box).

Where the pictures come from
- The add-on reads the camera's own video over RTSP (option lola_eyes_rtsp, which has the
  camera account's login in it, so it's never logged): its small stream at FEED_FPS
  pictures a second while her eyes are open, the last KEEP_S kept in memory; its full
  stream for one picture when she zooms. A Tapo's ".../stream1" is the full one, and
  ".../stream2" (worked out from it) the small one.
- Turning talks ONVIF to the camera itself (onvif_ptz.py, with the stream address's login):
  it says where it points, and goes straight to a direction. If that can't be reached, it
  goes through Home Assistant's ONVIF integration (onvif.ptz on lola_eyes_entity, else
  lola_webcam_entity), which can't say where it points: then the add-on runs it to its
  stops first (calibrate) and adds up every turn. Saved views are directions, kept in
  /data/eyes.json. The numbers for this camera (degrees per ONVIF unit, field of view,
  stream delay) are in TUNING, and can be changed in that file ("tune") without a new
  version; measure() works them out from how the picture moves.

Watching a film together on the TV (watch_room.py)
- The camera turns to the TV and stays there (film()): she can look and zoom, but not turn,
  her close looks don't move it, and her turns get the film's pictures (watch_mode.py)
  instead of a glimpse, with no looks of her own.

Places and walls
- Her places are fixed spots of the room by name ("sofa", "hallway", "tv"): each is the
  direction the camera faced when it was saved (views: pan, and tilt from level). She saves
  them (save_view), or Espen does on the camera page. Every picture she gets says which of
  them are in it and in which square, and which way the others are (places_text), worked
  out from where the camera points: no picture is looked at for that.
- Walls are directions with nothing to see (walls: from, to, in pan degrees), marked by
  Espen on the camera page. The camera may pass one but never stops facing it: a turn into
  a wall stops at its edge (off_walls), and a look around leaves them out (sweep). The
  camera page and watching the TV may turn it anywhere.
- The camera turned where it stands: one place found again shifts them all, the walls and
  the TV's direction too (shift: her "realign", or "It faces this place now" on the page).
  Moved somewhere else: they're all put aside (set_aside: her "moved", or the page), to be
  named again; bringing them back swaps them with the new ones.

When she can't see
- The webcam switch (lola_webcam_switch) is off: her eyes are closed, whatever she asks.
- Optional lola_eyes_privacy_switch: a switch that hides the lens while it's on (Tapo's
  privacy mode, e.g. from the Tapo Control integration). It's turned off while her eyes are
  open and on again LINGER_S after (active mode over, or her last look).

Nothing is saved: pictures stay in memory for KEEP_S. Her room's screen shows her
deliberate looks (zoom, turn, look around, a look of her own), as with her other cameras;
the small picture with each turn isn't shown there.
"""

from __future__ import annotations

import asyncio
import difflib
import io
import json
import logging
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp

from app import ha_agent, onvif_ptz

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
except ImportError:   # (the add-on has both; without them her eyes aren't offered)
    np = Image = ImageDraw = ImageFont = None

logger = logging.getLogger(__name__)

SETTINGS_FILE = Path(os.environ.get("EYES_SETTINGS", "/data/eyes.json"))
FFMPEG = os.environ.get("EYES_FFMPEG", "ffmpeg")

GLIMPSE_WIDTH = 640       # the small picture with each turn (640x360: about 300 tokens)
FEED_FPS = 2              # small-stream pictures a second while her eyes are open
KEEP_S = 20               # how long they're kept
FRESH_S = 3               # a picture older than this isn't "now"
FIRST_FRAME_S = 10        # how long a look waits for the small stream to start
FULL_S = 10               # ... and for one picture from the full stream
LINGER_S = 90             # after a look outside active mode, the stream (and the lens) stay open this long
LENS_S = 3.0              # the lens takes this long to come out (privacy switch off)
MEASURE_WAIT_S = 4.0      # measure(): how long a small turn is given before the next picture
COLUMNS, ROWS = "ABCDEFGH", 5
CLOSE_UP_MAX = 1024       # a close-up's longest side (about 800 tokens at most)
SHEET_TILE = (512, 288)   # each direction in a look around (3 x 2 of them: about 1200 tokens)
PERSON_KEEP_S = 20        # somebody who came into view while she was busy still counts this long
SWITCH_EVERY_S = 5        # how often the webcam switch is read while it matters
PERSON_EVERY_S = 2        # ... and the person sensor, in active mode
FIRST_LOOK_S = 60         # no look of her own this soon after active mode starts
DEFAULT_GAP_MIN = 3       # lola_eyes_gap_minutes: at least this long without the view before a look of her own
# Change between two pictures (0 = the same, about 1 = nothing alike), on small grey copies
# evened out for brightness, so the lights alone barely count:
SAME = 0.15               # below this, nothing has changed
BIG = 0.40                # above this, BIG_FRAMES pictures in a row: something happened
BIG_FRAMES = 3
NEAR_VIEW_DEG = 12        # this close to a saved view counts as facing it
CENTRE_OFF = 0.1          # a close look this far off the middle (of the picture's width or height) turns the camera to centre it
SETTLE_WAIT_S = 10        # her next turn waits at most this long for the camera to finish following a look
DRIFT_WAIT_S = 1.5        # ... and this long when it's only drifting while she talked
DRIFT_GAP_S = 15          # her eyes drift at most this often (the motor can be heard)
STEP = {"left": 30.0, "right": 30.0, "up": 15.0, "down": 15.0}   # a turn with no number
SWEEP_GAP = 60.0          # look around: directions this far apart ...
SWEEP_INSET = 25.0        # ... the outermost this far in from a wall or an end of its range ...
SWEEP_MAX = 6             # ... at most this many (3 x 2) ...
OPEN_MIN = 10.0           # ... and none in a gap between walls narrower than this
# Movement: the earlier pictures that come with one (each BEFORE_WIDTH wide, about 80 tokens)
BEFORE_S = (2.0, 1.0)     # this many seconds before it ...
BEFORE_WIDTH = 320        # ... when it differs from one of them at least TUNING's "moved"
# Keeping Espen in view
SEEN_STILL_S = 3.0        # somebody the person sensor notices counts as where the camera points once it's been still this long
BACK_MIN_DEG = 15.0       # turning back to where somebody was last noticed: only when it points further away than this
BACK_AFTER_S = 60.0       # after a look of her own somewhere else, back there after this long
HOLD_S = 90.0             # a turn she chose herself (her eyes tool) isn't undone by his talking for this long
QUIET_SENSOR_S = 1800.0   # active mode this long without the person sensor noticing anybody: a warning in the log
BACK_WAIT_S = 4.0         # her turn waits at most this long for the camera to turn back to him
# Looking about, and looking properly
DEFAULT_WANDER_MIN = 7.0  # a look somewhere else in the room about this often in active mode (camera page; 0: never)
WANDER_SPREAD = 0.3       # ... give or take this share of it
WANDER_QUIET_S = 45.0     # ... and only when she hasn't had a turn for this long
WANDER_AWAY_DEG = 40.0    # ... somewhere at least this far from where it points
MIDDLE = (0.3, 0.25, 0.7, 0.75)   # "the middle" for the close-up with a proper look (about 2.5x closer from the full stream)
SECOND_LOOK_GAP_S = 60.0  # a second look after her eyes drifted: at most this often
SECOND_LOOK_WAIT_S = 20.0 # ... once she's done talking and nobody else is, within this long

# This camera's numbers (a Tapo C260; checked against the real one with measure()). Each can
# be changed in SETTINGS_FILE under "tune".
# (Tapo C260 datasheet: lens 91.5 x 46.1 degrees, motor 340 x 70. The rest measured with measure().)
TUNING = {
    "pan_range": 340.0,        # degrees between its left and right stops
    "tilt_range": 70.0,        # ... its bottom and top stops
    "h_fov": 91.5,             # degrees its picture spans across ...
    "v_fov": 46.1,             # ... and up and down
    "x_deg": -175.0,           # degrees right per +1 of its own ONVIF x (measured 2026-12-09: x grows leftwards) ...
    "y_deg": 33.0,             # ... and up per +1 of its y
    "lag_s": 0.5,              # how far its stream runs behind where it says it points
    "pan_per_unit": 172.0,     # through Home Assistant: degrees a relative move of distance 1.0 turns it sideways ...
    "tilt_per_unit": 33.0,     # ... and up or down
    "deg_per_s": 1.7,          # how fast those turn it (measured: slowly)
    "settle_s": 1.2,           # after a turn, until a picture is still and sharp
    "stop_s": 7.0,             # turning this long at full speed reaches a stop from anywhere
    "level_tilt": 0.0,         # the tilt (from the middle of its range) that looks straight ahead
    "pan_sign": -1.0,          # -1: the camera turns left when ONVIF says RIGHT (the C260 does)
    "tilt_sign": 1.0,          # -1: ... down when it says UP
    "moved": 0.05,             # how much a picture must differ from one BEFORE_S earlier to count as movement (change())
}
SWEEP = (-150.0, -90.0, -30.0, 30.0, 90.0, 150.0)   # look around: these directions, 3 x 2

ACTIONS = ("look", "zoom", "turn", "look_around", "save_view", "forget_view", "realign", "moved")
TOOL_NAME = "eyes"
TOOL = {
    "name": TOOL_NAME,
    "description": (
        "Your eyes: the camera in Espen's living room. You see the pictures yourself. They have "
        "letters A-H along the top and numbers 1-5 down the side, so you can point at a square "
        "like C3 (squares mean the last whole picture you were given). Turning is yours to do, "
        "like turning your head: never ask whether you should and don't offer to, just do it. "
        "Where you look is up to you all the time, not only when you're asked: when Espen talks to "
        "you and isn't in your picture, turn to where he is, as anybody turns to whoever is "
        "talking to them. When Espen asks you to look at something (or at him), or wants to know something "
        "you'd have to see, don't answer from a glance: first turn to what matters (do 'turn' "
        "with at = its square), then answer from the new picture. Only skip that when it's in "
        "the middle already (D3 or E3). When it isn't in the picture at all, turn to the saved "
        "view where it should be, or look_around and then turn to it. While you're just "
        "talking, let your eyes wander as anybody's do: [eyes C3] or [eyes sofa] (a square, or "
        "one of your places) anywhere in your reply (never spoken) turns the camera there while "
        "you talk, for whatever has caught your interest or whoever you're talking to. do: 'look' (what's in front of you now); 'zoom' with at = a square or a range like 'C3' or 'B2-D4' (a sharp "
        "close-up from the camera's full picture; when it's off the middle, the camera then "
        "turns to put it in the middle, as eyes follow what they look at); 'turn' with to = a "
        "saved view, 'home', or a direction like 'left 40' or 'up 15' (degrees), or with at = a "
        "square to centre (a few seconds, then you get the new view); 'look_around' (the whole room in one picture, about 25 "
        "seconds: to find something out of view); 'save_view' with name (names the place you're "
        "facing, e.g. 'sofa', to turn back to later: fixed parts of the room only, never things "
        "that get moved around); 'forget_view' with name; 'realign' with name and at (Espen "
        "turned the camera where it stands: that place is at this square of your last picture "
        "now, and all your places shift with it); 'moved' (only when Espen says he moved the "
        "camera somewhere else: your places are put aside, then look_around and name them "
        "again). Each picture says which of your places are in it. Walls Espen marked have "
        "nothing to see, and the camera never stops facing them. In active mode a "
        "small picture of what's in front of you already comes with each turn. Otherwise use "
        "your eyes when Espen asks you to, or when seeing would help with what he asked. They "
        "only work while he has the camera switched on."),
    "input_schema": {
        "type": "object",
        "properties": {
            "do": {"type": "string", "enum": list(ACTIONS)},
            "at": {"type": "string"},
            "to": {"type": "string"},
            "name": {"type": "string"},
        },
        "required": ["do"],
    },
}

LOOK_PROMPT = (
    "(Not said by the user. A look of your own, because {why}.{glanced} {pictures}{turn_first} "
    "Don't describe it: anybody there sees it too. If it gives you something "
    "to say, say it in a sentence or two: a reaction, a question, a joke. If not, reply only "
    "[quiet].)")
TURN_FIRST = (" If something in it interests you and isn't in the middle, turn to it first (your eyes: turn, "
              "with at = its square), before you say anything.")   # (only when she had no glance first)
GLANCE = ("That's a first glance. If what matters isn't in the middle, turn to it now (turn, with at = its "
          "square) and answer from that picture. Don't ask first.")
LOOK_WHY = {"person": "the camera noticed somebody moving", "change": "the view changed a lot",
            "wander": "it's been quiet for a while and you looked about: the camera turned to {where}"}
# The quiet glance before a look of her own (her, through claude_brain.ask_aside; never spoken)
GLANCE_TOOL = {
    "name": "glance",
    "description": "Where in this picture you'd like to look properly, if anywhere.",
    "input_schema": {
        "type": "object",
        "properties": {"at": {"type": "string", "description": (
            "A square like C3: the camera turns to put it in the middle, and you get that view and a "
            "closer picture of it before you say anything. 'here': what interests you is in the middle "
            "already. 'nothing': nothing in it interests you, and you say nothing.")}},
        "required": ["at"],
    },
}
GLANCE_PROMPT = (
    "(Not said by anybody, and nothing you answer here is spoken: a glance through your eyes, the "
    "camera in Espen's living room, because {why}. {view}Letters along the top, numbers down the "
    "side. Is there anything in this picture you'd like to look at properly? Answer with glance.)")
SECOND_LOOK_PROMPT = (
    "(Not said by the user. While you talked, your eyes turned to {where}: it's in the middle of your "
    "view now. {pictures} If it gives you something to add to what you said, say it in a sentence "
    "or two. If not, reply only [quiet].)")
BEFORE_WORDS = (f"The first two pictures are smaller ones from {BEFORE_S[0]:g} and {BEFORE_S[1]:g} seconds "
                "before the one with the grid.")
CLOSED = "Your eyes are closed: Espen has the camera switched off."


@dataclass
class Frame:
    at: float         # time.monotonic() when it arrived
    jpeg: bytes       # GLIMPSE_WIDTH wide
    thumb: object     # small grey copy, evened out (for change)


@dataclass
class Seen:
    """What a look gives her: words, and the pictures (JPEGs) with them."""
    text: str
    pictures: list[bytes]
    view: Frame | None = None   # a whole view she now has (she knows what's in front of her)


# ---------- pictures ----------

def thumb(jpeg: bytes):
    """A 32x18 grey copy, evened out for brightness (for change())."""
    image = Image.open(io.BytesIO(jpeg))
    image.draft("L", (80, 45))   # (decodes a JPEG at a fraction of its size: quick)
    small = np.asarray(image.convert("L").resize((32, 18)), np.float32)
    small = small - small.mean()
    spread = small.std()
    return small / spread if spread > 2 else small / 2   # (a dark, flat picture: kept small)


def change(a, b) -> float:
    """How different two thumbs are: 0 the same, about 1 nothing alike."""
    if a is None or b is None:
        return 1.0
    return float(np.mean(np.abs(a - b))) / 1.13


def shift(a: bytes, b: bytes, width: int = 160, with_peak: bool = False):
    """How far the picture moved from a to b, as fractions of its width and height (phase
    correlation; positive: things moved right / down, i.e. the camera turned left / up).
    with_peak: also how clear the match was (about 10+ is clear, under 5 doubtful)."""
    def grey(jpeg):
        image = Image.open(io.BytesIO(jpeg)).convert("L")
        image = image.resize((width, round(width * image.height / image.width)))
        arr = np.asarray(image, np.float32)
        arr = arr - arr.mean()
        return arr * np.outer(np.hanning(arr.shape[0]), np.hanning(arr.shape[1]))
    fa, fb = np.fft.fft2(grey(a)), np.fft.fft2(grey(b))
    cross = fb * np.conj(fa)
    corr = np.fft.ifft2(cross / (np.abs(cross) + 1e-9)).real
    y, x = np.unravel_index(int(np.argmax(corr)), corr.shape)
    h, w = corr.shape
    if y > h // 2:
        y -= h
    if x > w // 2:
        x -= w
    if with_peak:
        return x / w, y / h, float(corr.max() / (corr.std() + 1e-12))
    return x / w, y / h


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:   # (older Pillow: one small font)
        return ImageFont.load_default()


def _label(draw, xy: tuple[float, float], text: str, font, anchor: str, stroke: int = 2) -> None:
    """White text with a dark edge; anchored where the font allows it."""
    try:
        draw.text(xy, text, font=font, fill="white", anchor=anchor, stroke_width=stroke, stroke_fill="black")
    except (ValueError, TypeError):   # (a bitmap font: no anchors, no edge)
        draw.text((xy[0] - (4 if anchor[0] == "m" else 0), xy[1] - (6 if anchor[1] == "m" else 0)), text, font=font, fill="white")


def _scaled(jpeg: bytes, width: int) -> bytes:
    """A JPEG made `width` wide (if it's wider)."""
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    if image.width > width:
        image = image.resize((width, round(image.height * width / image.width)))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def with_grid(jpeg: bytes) -> bytes:
    """The picture with A-H along the top and 1-5 down the left side, and small ticks between."""
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = image.size
    draw, font = ImageDraw.Draw(image), _font(max(11, h // 26))
    cw, rh = w / len(COLUMNS), h / ROWS
    for i, letter in enumerate(COLUMNS):
        if i:
            draw.line([(i * cw, 0), (i * cw, h // 40 + 3)], fill="white", width=1)
        _label(draw, ((i + 0.5) * cw, 2), letter, font, "ma")
    for j in range(ROWS):
        if j:
            draw.line([(0, j * rh), (w // 70 + 3, j * rh)], fill="white", width=1)
        _label(draw, (4, (j + 0.5) * rh), str(j + 1), font, "lm")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def area(text: str) -> tuple[float, float, float, float] | None:
    """'C3' or 'B2-D4' as (left, top, right, bottom), fractions of the picture."""
    cells = re.findall(r"([A-Ha-h])\s*([1-5])", text or "")
    if not cells or len(cells) > 2:
        return None
    cols = [COLUMNS.index(c.upper()) for c, _ in cells]
    rows = [int(r) - 1 for _, r in cells]
    return (min(cols) / len(COLUMNS), min(rows) / ROWS, (max(cols) + 1) / len(COLUMNS), (max(rows) + 1) / ROWS)


def close_up(jpeg: bytes, box: tuple[float, float, float, float]) -> tuple[bytes, float]:
    """The part of a picture in box, widened to 16:9 round its middle, no bigger than
    CLOSE_UP_MAX. Returns (JPEG, how many times closer than the whole picture)."""
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    W, H = image.size
    x0, y0, x1, y1 = box[0] * W, box[1] * H, box[2] * W, box[3] * H
    cw, ch = x1 - x0, y1 - y0
    if cw / ch < 16 / 9:
        cw = ch * 16 / 9
    else:
        ch = cw * 9 / 16
    cw, ch = min(cw, W), min(ch, H)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    left = min(max(cx - cw / 2, 0), W - cw)
    top = min(max(cy - ch / 2, 0), H - ch)
    part = image.crop((round(left), round(top), round(left + cw), round(top + ch)))
    part.thumbnail((CLOSE_UP_MAX, CLOSE_UP_MAX))
    out = io.BytesIO()
    part.save(out, "JPEG", quality=88)
    return out.getvalue(), W / cw


def sheet(tiles: list[tuple[str, bytes]]) -> bytes:
    """Pictures side by side, 3 to a row, each with its label at the top."""
    tw, th = SHEET_TILE
    rows = (len(tiles) + 2) // 3
    board = Image.new("RGB", (tw * 3, th * rows), "black")
    draw, font = ImageDraw.Draw(board), _font(18)
    for i, (label, jpeg) in enumerate(tiles):
        x, y = (i % 3) * tw, (i // 3) * th
        if jpeg:
            tile = Image.open(io.BytesIO(jpeg)).convert("RGB").resize((tw, th))
            board.paste(tile, (x, y))
        draw.rectangle([x, y, x + tw - 1, y + th - 1], outline="black", width=2)
        _label(draw, (x + tw // 2, y + 4), label, font, "ma", stroke=3)
    out = io.BytesIO()
    board.save(out, "JPEG", quality=85)
    return out.getvalue()


def direction(pan: float, tilt: float) -> str:
    """'left 40°, a little up' and the like (pan, tilt from straight ahead)."""
    side = "straight ahead" if abs(pan) < 5 else f"{'left' if pan < 0 else 'right'} {abs(pan):.0f}°"
    if abs(tilt) >= 5:
        side += f", {'up' if tilt > 0 else 'down'} {abs(tilt):.0f}°"
    return side


def turned_words(pan: float, tilt: float) -> str:
    """'left 17°, down 9°': a turn by this much (not a direction)."""
    parts = [f"{'left' if pan < 0 else 'right'} {abs(pan):.0f}°"] if abs(pan) >= 1 else []
    if abs(tilt) >= 1:
        parts.append(f"{'up' if tilt > 0 else 'down'} {abs(tilt):.0f}°")
    return ", ".join(parts) or "not at all"


def limit_note(asked: tuple[float, float], moved: tuple[float, float], why: str = "") -> str:
    """What stopped a turn short: ' (The camera can't turn any lower.)' and the like."""
    ends = []
    if asked[0] - moved[0] < -1:
        ends.append("further left")
    elif asked[0] - moved[0] > 1:
        ends.append("further right")
    if asked[1] - moved[1] < -1:
        ends.append("any lower")
    elif asked[1] - moved[1] > 1:
        ends.append("any higher")
    return f" (The camera can't turn {' or '.join(ends)}{why}.)" if ends else ""


def _walls(value) -> list[list[float]]:
    """Walls as saved ([[from, to], ...], pan degrees): checked, in order, overlapping ones joined."""
    walls = []
    for wall in value if isinstance(value, list) else []:
        try:
            a, b = sorted((float(wall[0]), float(wall[1])))
        except (TypeError, ValueError, IndexError):
            continue
        if b - a >= 1:
            walls.append([round(a, 1), round(b, 1)])
    joined: list[list[float]] = []
    for a, b in sorted(walls):
        if joined and a <= joined[-1][1]:
            joined[-1][1] = max(joined[-1][1], b)
        else:
            joined.append([a, b])
    return joined


def wall_at(pan: float, walls) -> tuple[float, float] | None:
    """The wall this direction is in (its edges aren't), if any."""
    for a, b in walls:
        if a < pan < b:
            return (a, b)
    return None


def off_walls(target: float, now: float | None, walls) -> tuple[float, tuple[float, float] | None]:
    """A direction to turn to, out of a wall it's in: that wall's edge on the side the camera
    is on (else the nearer edge). (direction, the wall it was in or None)."""
    wall = wall_at(target, walls)
    if wall is None:
        return target, None
    a, b = wall
    if now is not None and now <= a:
        return a, wall
    if now is not None and now >= b:
        return b, wall
    return (a if target - a <= b - target else b), wall


def wall_words(wall) -> str:
    return f"{direction(wall[0], 0)} to {direction(wall[1], 0)}"


def wall_note(wall) -> str:
    """Why a turn stopped short at a wall."""
    return f" (That way is only wall ({wall_words(wall)}), so it stopped at the edge.)"


def sweep(walls, limit: float) -> list[float]:
    """Look around: directions spread over the open parts of its range (SWEEP when there are
    no walls)."""
    if not walls:
        return list(SWEEP)
    parts, start = [], -limit
    for a, b in walls:
        if min(a, limit) > start:
            parts.append((start, min(a, limit)))
        start = max(start, b)
    if start < limit:
        parts.append((start, limit))
    if len(parts) > 1:
        parts = [part for part in parts if part[1] - part[0] >= OPEN_MIN] or parts
    out = []
    for a, b in parts:
        inner = (b - a) - 2 * SWEEP_INSET
        n = round(inner / SWEEP_GAP) + 1 if inner > 0 else 1
        out += [a + SWEEP_INSET + inner * i / (n - 1) for i in range(n)] if n > 1 else [(a + b) / 2]
    if len(out) > SWEEP_MAX:
        out = [out[round(i * (len(out) - 1) / (SWEEP_MAX - 1))] for i in range(SWEEP_MAX)]
    return [round(pan, 1) for pan in out]


def places_text(pan: float, tilt: float, places: dict, tune: dict) -> str:
    """Which places are in a picture taken facing (pan, tilt from level), and in which
    square; which way the others are. 'In this picture: sofa (around C4). Out of view:
    hallway (left 70°).'"""
    inside, outside = [], []
    for name, (p, t) in places.items():
        dp, dt = p - pan, t - tilt
        x, y = 0.5 + dp / tune["h_fov"], 0.5 - dt / tune["v_fov"]
        if 0 <= x < 1 and 0 <= y < 1:
            inside.append((x, f"{name} (around {COLUMNS[int(x * len(COLUMNS))]}{int(y * ROWS) + 1})"))
        else:
            outside.append((abs(dp), f"{name} ({turned_words(dp, dt if abs(dp) < tune['h_fov'] / 2 else 0)})"))
    parts = []
    if inside:
        parts.append("In this picture: " + ", ".join(text for _, text in sorted(inside)) + ".")
    if outside:
        parts.append("Out of view: " + ", ".join(text for _, text in sorted(outside)) + ".")
    return " ".join(parts)


def _redact(text: str) -> str:
    """No login in the log (rtsp://user:password@...)."""
    return re.sub(r"(\w+://)[^/@\s]+@", r"\1…@", text)


def _input_args(url: str) -> list[str]:
    if url.startswith("lavfi:"):   # (tests: ffmpeg's own test pictures)
        return ["-re", "-f", "lavfi", "-i", url[6:]]
    return ["-rtsp_transport", "tcp", "-timeout", "5000000", "-i", url]


# ---------- the small stream ----------

class Feed:
    """The camera's small stream, FEED_FPS pictures a second, while it's wanted."""

    def __init__(self, url: str, filters: str = "", quality: int = 5, name: str = "the camera's stream") -> None:
        self.url = url
        self.filters = filters   # ffmpeg's -vf (default: FEED_FPS pictures a second, GLIMPSE_WIDTH wide)
        self.quality = quality   # its JPEG quality (-q:v: 2 best, 31 worst)
        self.name = name         # for the log
        self.frames: deque[Frame] = deque()
        self.wanted = False
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._new = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        self.wanted = True
        if not self.running:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self.wanted = False
        if self._proc is not None and self._proc.returncode is None:
            self._proc.kill()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self.frames.clear()

    def latest(self, fresh_s: float = FRESH_S) -> Frame | None:
        if self.frames and time.monotonic() - self.frames[-1].at <= fresh_s:
            return self.frames[-1]
        return None

    def near(self, when: float, within: float = 0.6) -> Frame | None:
        """The kept picture closest to `when` (time.monotonic()), if one is that close."""
        best = min(self.frames, key=lambda f: abs(f.at - when), default=None)
        return best if best is not None and abs(best.at - when) <= within else None

    async def next_after(self, when: float, timeout: float = FIRST_FRAME_S) -> Frame | None:
        """The first picture that arrives after `when` (time.monotonic())."""
        until = time.monotonic() + timeout
        while True:
            if self.frames and self.frames[-1].at > when:
                return self.frames[-1]
            left = until - time.monotonic()
            if left <= 0:
                return None
            self._new.clear()
            try:
                await asyncio.wait_for(self._new.wait(), left)
            except asyncio.TimeoutError:
                return None

    async def _run(self) -> None:
        failures = 0
        while self.wanted:
            started = time.monotonic()
            error = await self._read_once()
            if not self.wanted:
                return
            failures = failures + 1 if time.monotonic() - started < 30 else 1
            logger.warning(f"👁️ {self.name} stopped{': ' + error if error else ''}; again in {min(30, 3 * failures)}s")
            await asyncio.sleep(min(30, 3 * failures))

    async def _read_once(self) -> str:
        args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-fflags", "nobuffer",
                *_input_args(self.url), "-an", "-vf", self.filters or f"fps={FEED_FPS},scale={GLIMPSE_WIDTH}:-2",
                "-c:v", "mjpeg", "-q:v", str(self.quality), "-f", "image2pipe", "-"]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            return f"couldn't run ffmpeg ({e.__class__.__name__})"
        last_error: list[bytes] = []

        async def drain() -> None:   # (read it all, or ffmpeg could stall on a full pipe)
            async for line in self._proc.stderr:
                if line.strip():
                    last_error[:] = [line]
        errors = asyncio.create_task(drain())
        buffer = b""
        try:
            while True:
                chunk = await self._proc.stdout.read(65536)
                if not chunk:
                    break
                buffer += chunk
                while True:
                    start = buffer.find(b"\xff\xd8")
                    if start < 0:
                        buffer = b""
                        break
                    end = buffer.find(b"\xff\xd9", start + 2)
                    if end < 0:
                        buffer = buffer[start:]
                        break
                    jpeg, buffer = buffer[start:end + 2], buffer[end + 2:]
                    self._add(jpeg)
        finally:
            if self._proc.returncode is None:
                self._proc.kill()
            await self._proc.wait()
        try:
            await asyncio.wait_for(errors, 2)
        except Exception:
            errors.cancel()
        err = last_error[0].decode("utf-8", "replace").strip() if last_error else ""
        return _redact(err or f"ffmpeg ended ({self._proc.returncode})")[:200]

    def _add(self, jpeg: bytes) -> None:
        try:
            small = thumb(jpeg)
        except Exception:
            return
        now = time.monotonic()
        self.frames.append(Frame(now, jpeg, small))
        while self.frames and now - self.frames[0].at > KEEP_S:
            self.frames.popleft()
        self._new.set()


async def full_picture(url: str) -> bytes | None:
    """One picture from the camera's full stream (a few seconds: it waits for a whole frame)."""
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", *_input_args(url),
            "-an", "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "3", "-f", "image2pipe", "-"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as e:
        logger.warning(f"👁️ couldn't run ffmpeg: {e.__class__.__name__}")
        return None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), FULL_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning(f"👁️ no full picture from the camera within {FULL_S}s")
        return None
    if not out.startswith(b"\xff\xd8"):
        text = err.decode("utf-8", "replace").strip().splitlines()
        logger.warning(f"👁️ no full picture from the camera: {_redact(text[-1] if text else str(proc.returncode))[:200]}")
        return None
    return out


# ---------- turning ----------

class Turning:
    """The camera's motor. Directions are degrees from the middle of its range (pan: right is
    positive; tilt: up is positive).
    - Best: the camera's own ONVIF (onvif_ptz.Camera). It says where it points and goes
      straight to a direction: x_deg / y_deg are degrees per unit of its own x / y (negative
      when x grows to the left), lag_s how far the stream runs behind where it says it points.
    - Else Home Assistant's onvif.ptz on the camera entity, which only sends moves: the
      add-on keeps count from the stops (calibrate), with pan_per_unit, pan_sign, etc."""

    def __init__(self, entity: str, tune: dict, cam: onvif_ptz.Camera | None = None) -> None:
        self.entity = entity
        self.tune = tune
        self.cam = cam
        self.pan: float | None = None
        self.tilt: float | None = None
        self._tried = -1e9
        self.walls: list[list[float]] = []   # (Eyes's own list: directions it never stops facing)
        self.last_wall: tuple[float, float] | None = None   # the wall that stopped its last turn short
        self.moved_at = -1e9   # when its last turn ended (time.monotonic()): pictures before then show another view

    @property
    def known(self) -> bool:
        return self.pan is not None and self.tilt is not None

    @property
    def by_camera(self) -> bool:
        return self.cam is not None and self.cam.ready

    async def direct(self) -> bool:
        """The camera's own ONVIF can be used (tried again at most every minute)."""
        if self.cam is None:
            return False
        if not self.cam.ready and time.monotonic() - self._tried > 60:
            self._tried = time.monotonic()
            if await self.cam.connect():
                logger.info("👁️ turning through the camera's own ONVIF (it says where it points)")
            else:
                logger.warning(f"👁️ the camera's own ONVIF: {self.cam.problem}"
                               + ("; turning through Home Assistant instead" if self.entity else ""))
        return self.cam.ready

    async def refresh(self) -> bool:
        """Where it points, asked of the camera (when it can say). True when known."""
        if not await self.direct():
            return self.known
        try:
            status = await self.cam.status()
        except onvif_ptz.OnvifError as e:
            logger.warning(f"👁️ couldn't ask the camera where it points: {e}")
            return self.known
        if "x" in status:
            self.pan, self.tilt = status["x"] * self.tune["x_deg"], status["y"] * self.tune["y_deg"]
        return self.known

    def _limits(self) -> tuple[float, float]:
        t = self.tune
        if self.by_camera:
            return abs(t["x_deg"]), abs(t["y_deg"])
        return t["pan_range"] / 2, t["tilt_range"] / 2

    def _aim(self, pan: float, walls: bool = True) -> float:
        """A direction to turn to, within its range and (walls) out of the walls: last_wall
        says which one it was in."""
        pan_limit = self._limits()[0]
        pan = min(max(pan, -pan_limit), pan_limit)
        self.last_wall = None
        if walls and self.walls:
            pan, self.last_wall = off_walls(pan, self.pan, self.walls)
        return pan

    def room(self, pan: float, tilt: float) -> tuple[float, float]:
        """How much of a turn by (pan, tilt) fits in its range from where it points, short of
        the walls (all of it when that isn't known)."""
        if not self.known:
            self.last_wall = None
            return pan, tilt
        tilt_limit = self._limits()[1]
        return (self._aim(self.pan + pan) - self.pan,
                min(max(self.tilt + tilt, -tilt_limit), tilt_limit) - self.tilt)

    def at_ends(self) -> list[str]:
        """The ends of its range it's at, in words ('as low as it goes')."""
        if not self.known:
            return []
        pan_limit, tilt_limit = self._limits()
        ends = []
        if self.pan <= -pan_limit + 1:
            ends.append("as far left as it goes")
        elif self.pan >= pan_limit - 1:
            ends.append("as far right as it goes")
        if self.tilt <= -tilt_limit + 1:
            ends.append("as low as it goes")
        elif self.tilt >= tilt_limit - 1:
            ends.append("as high as it goes")
        return ends

    async def _go(self, pan: float, tilt: float) -> None:
        """Straight there (the camera's own ONVIF), and wait until it's there: by where it says
        it points, since its "moving" isn't to be trusted (a C260 always says no). It starts
        a few seconds after being told, then turns fast. Then lag_s for the stream."""
        t = self.tune
        x = max(-1.0, min(1.0, pan / t["x_deg"]))
        y = max(-1.0, min(1.0, tilt / t["y_deg"]))
        await self.cam.absolute(x, y)
        start = time.monotonic()
        last, last_change, changed = None, start, False
        while time.monotonic() - start < 12:
            status = await self.cam.status()
            at = (status.get("x", x), status.get("y", y))
            if abs(at[0] - x) < 0.01 and abs(at[1] - y) < 0.02:
                break
            if last is not None and (abs(at[0] - last[0]) > 0.002 or abs(at[1] - last[1]) > 0.002):
                changed, last_change = True, time.monotonic()
            last = at
            if changed and time.monotonic() - last_change > 1.0:
                break   # (stopped short of it: the end of its range)
            if not changed and time.monotonic() - start > 7:
                break   # (it isn't going anywhere)
            await asyncio.sleep(0.3)
        await self.refresh()
        await asyncio.sleep(t["lag_s"] + t["settle_s"])
        self.moved_at = time.monotonic()

    async def _ptz(self, **data) -> None:
        if not self.entity:
            raise RuntimeError(f"the camera can't be turned ({self.cam.problem if self.cam else 'no camera entity'})")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            async with http.post(f"{ha_agent.HA_API}/services/onvif/ptz", json={"entity_id": self.entity, **data},
                                 headers=ha_agent._headers()) as r:
                if r.status >= 300:
                    raise RuntimeError(f"Home Assistant wouldn't turn the camera (HTTP {r.status})")

    def word(self, axis: str, positive: bool) -> str:
        """The ONVIF word that turns it right (pan) or up (tilt) when positive, as this camera
        has them (pan_sign, tilt_sign)."""
        if self.tune[f"{axis}_sign"] < 0:
            positive = not positive
        return ("RIGHT" if positive else "LEFT") if axis == "pan" else ("UP" if positive else "DOWN")

    async def calibrate(self) -> None:
        """Where it points known again: asked of the camera, or else by running it to its left
        and bottom stops."""
        if await self.direct() and await self.refresh():
            return
        t = self.tune
        for _ in range(max(1, round(t["stop_s"]))):   # (Home Assistant's continuous moves last at most 1 s)
            await self._ptz(move_mode="ContinuousMove", pan=self.word("pan", False), tilt=self.word("tilt", False),
                            speed=1.0, continuous_duration=1.0)
        await asyncio.sleep(0.5)
        self.pan, self.tilt = -t["pan_range"] / 2, -t["tilt_range"] / 2
        logger.info("👁️ the camera found its stops (where it points is known again)")

    async def by(self, pan: float, tilt: float, walls: bool = True) -> tuple[float, float]:
        """Turn by these many degrees (kept within its range and, with walls, out of them,
        when where it points is known). Returns how far it really turned."""
        t = self.tune
        if await self.direct() and await self.refresh():
            tilt_limit = self._limits()[1]
            start = (self.pan, self.tilt)
            await self._go(self._aim(self.pan + pan, walls), min(max(self.tilt + tilt, -tilt_limit), tilt_limit))
            return self.pan - start[0], self.tilt - start[1]
        self.last_wall = None
        if self.known:
            tilt_limit = self._limits()[1]
            pan = self._aim(self.pan + pan, walls) - self.pan
            tilt = min(max(self.tilt + tilt, -tilt_limit), tilt_limit) - self.tilt
        for degrees, per_unit, axis in ((pan, t["pan_per_unit"], "pan"), (tilt, t["tilt_per_unit"], "tilt")):
            if abs(degrees) < 1:
                continue
            units = abs(degrees) / per_unit
            while units > 0.001:   # (one relative move goes at most distance 1.0)
                step = min(1.0, units)
                await self._ptz(move_mode="RelativeMove", **{axis: self.word(axis, degrees > 0)},
                                distance=round(step, 4), speed=1.0)
                await asyncio.sleep(step * per_unit / t["deg_per_s"])
                units -= step
        if self.known:
            self.pan, self.tilt = self.pan + pan, self.tilt + tilt
        await asyncio.sleep(t["settle_s"])
        self.moved_at = time.monotonic()
        return pan, tilt

    async def to(self, pan: float, tilt: float, walls: bool = True) -> None:
        if await self.direct():
            tilt_limit = self._limits()[1]
            await self._go(self._aim(pan, walls), min(max(tilt, -tilt_limit), tilt_limit))
            return
        if not self.known:
            await self.calibrate()
        await self.by(pan - self.pan, tilt - self.tilt, walls)


# ---------- her eyes ----------

class Eyes:
    def __init__(self) -> None:
        self.rtsp = os.environ.get("LOLA_EYES_RTSP", "").strip()
        self.entity = (os.environ.get("LOLA_EYES_ENTITY", "").strip()   # (its own, so the webcam option can stay
                       or os.environ.get("LOLA_WEBCAM_ENTITY", "").strip())   # the USB webcam for watching TV)
        self.switch = os.environ.get("LOLA_WEBCAM_SWITCH", "").strip() or "input_boolean.lola_webcam"
        self.privacy = os.environ.get("LOLA_EYES_PRIVACY_SWITCH", "").strip()
        self.person = os.environ.get("LOLA_EYES_PERSON_SENSOR", "").strip()
        try:
            self.gap_s = max(1.0, float(os.environ.get("LOLA_EYES_GAP_MINUTES") or DEFAULT_GAP_MIN)) * 60
        except ValueError:
            self.gap_s = DEFAULT_GAP_MIN * 60
        self.configured = bool(self.rtsp) and np is not None
        self.full_url = self.rtsp
        self.small_url = self.rtsp[:-1] + "2" if self.rtsp.endswith("/stream1") else self.rtsp
        self.settings = self._load()
        self.tune = TUNING | {k: float(v) for k, v in (self.settings.get("tune") or {}).items() if k in TUNING}
        self.views: dict[str, list[float]] = dict(self.settings.get("views") or {})
        self.walls: list[list[float]] = _walls(self.settings.get("walls"))   # (turning has this same list)
        self.on_shift: Callable[[float], None] | None = None   # the places shifted: the TV's direction too (watch_mode)
        self.feed = Feed(self.small_url)
        self.cam = onvif_ptz.Camera(self.rtsp) if self.rtsp else None   # (its own ONVIF, for where it points)
        self.turning = Turning(self.entity, self.tune, self.cam) if (self.entity or self.cam) else None
        if self.turning is not None:
            self.turning.walls = self.walls
        self.keep_in_view = bool(self.settings.get("keep_in_view", True))   # (camera page)
        try:
            self.wander_min = max(0.0, float(self.settings.get("wander_minutes", DEFAULT_WANDER_MIN)))
        except (TypeError, ValueError):
            self.wander_min = DEFAULT_WANDER_MIN
        seen = self.settings.get("person_seen")
        self.person_seen: list[float] | None = (   # where it pointed (pan, raw tilt) when it last noticed somebody ...
            [float(seen[0]), float(seen[1])] if isinstance(seen, list) and len(seen) == 2 else None)
        self.person_seen_at = float(self.settings.get("person_seen_at") or 0)   # ... and when (time.time())
        self.on_look: Callable[[str, list[bytes]], Awaitable[str]] | None = None
        self.on_glance: Callable[[str, bytes], Awaitable[str | None]] | None = None
        self._ready: Callable[[], Awaitable[bool]] | None = None
        self._active: Callable[[], bool] = lambda: False
        self._free: Callable[[], bool] = lambda: False
        self._switch_state, self._switch_read = "unknown", 0.0
        self._until = 0.0                # the stream stays on until then (a look outside active mode)
        self._opened_at = 0.0            # when active mode last opened her eyes
        self._was_active = False
        self._hidden: bool | None = None   # the lens (privacy switch), as last set
        self._seen: Frame | None = None  # the last whole view she had ...
        self._seen_at = 0.0              # ... and when she last had the view (also "unchanged")
        self._big = 0
        self._person_on, self._person_read, self._person_at = None, 0.0, -1e9
        self._look_picture: bytes | None = None   # the picture of her last look of her own
        self._looking = False            # a look of her own is under way
        self._closed_told = False
        self._lock = asyncio.Lock()      # one look at a time (a turn takes a while)
        self._task: asyncio.Task | None = None
        self._moves: deque = deque(maxlen=20)    # the camera following her looks: (when done, pan, tilt) ...
        self._given_at = 0.0             # ... and the time of the last whole picture she was given
        self._gaze: asyncio.Task | None = None   # the camera following a close look (or drifting), while it does
        self._gaze_wait = SETTLE_WAIT_S  # how long her next turn waits for that
        self._gaze_why = "to what you looked at last"   # where it's turning, for her turn while it is
        self._drifted_at = -1e9          # when her eyes last drifted
        self.watching = False            # on the TV for watching a film together (film())
        self._chose_at = -1e9            # when she last turned it herself (her eyes tool)
        self._back_due = 0.0             # when it should turn back to where somebody was last noticed (0: it shouldn't)
        self._wander_at = 0.0            # when she next looks about (0: not set yet)
        self._looked_at: dict[str, float] = {}   # her places: when she last looked at each (looking about)
        self._second_at = -1e9           # her last second look after her eyes drifted
        self.person_on_at = 0.0          # when the person sensor last noticed somebody (time.time(); 0: not since starting)
        self._person_mono = -1e9         # ... the same, time.monotonic()
        self._pos_read = -1e9            # when where the camera points was last asked (for noting where somebody is)
        self._quiet_warned = False       # warned that the person sensor stays quiet (once per active mode)

    # ----- setup -----

    def connect(self, *, active: Callable[[], bool], free: Callable[[], bool],
                on_look: Callable[[str, list[bytes]], Awaitable[str]],
                on_glance: Callable[[str, bytes], Awaitable[str | None]] | None = None,
                ready: Callable[[], Awaitable[bool]] | None = None) -> None:
        """active(): active mode is on. free(): nobody's talking and nothing's being answered.
        on_look(text, pictures): async, she gets a turn of her own with the pictures; returns
        "ok…", "quiet" or why not (websocket_handler's _say_unprompted). on_glance(text,
        picture): async, her quiet glance (GLANCE_TOOL's "at"), or None when there's none to
        be had (then her look goes as before, with TURN_FIRST). ready(): async, whether she can
        have a look of her own at all now (asked before the camera turns for one)."""
        self._active, self._free, self.on_look, self.on_glance = active, free, on_look, on_glance
        self._ready = ready

    async def start(self) -> None:
        if not self.configured:
            if self.rtsp and np is None:
                logger.warning("👁️ her eyes need numpy and Pillow, which aren't here")
            return
        if self.entity and not self.person:
            self.person = await self._find_person_sensor()
        if self.turning is not None:
            await self.turning.refresh()
        by = ("the camera's own ONVIF to turn" if self.turning is not None and self.turning.by_camera
              else f"{self.entity} to turn" if self.entity else "no turning")
        logger.info(f"👁️ her eyes: the camera's stream and {by}"
                    f"; switch {self.switch}; looks of her own at most every {self.gap_s / 60:g} min"
                    + (f", when {self.person} sees somebody" if self.person else ", when the picture changes a lot")
                    + (f"; lens hidden by {self.privacy}" if self.privacy else ""))
        self._task = asyncio.create_task(self._mind())

    def _load(self) -> dict:
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        self.settings["views"] = self.views
        self.settings["walls"] = self.walls
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(self.settings, indent=1), encoding="utf-8")
        except OSError as e:
            logger.warning(f"👁️ couldn't save her views: {e!r}")

    def set_tune(self, changes: dict) -> dict:
        """Change some of TUNING (kept in SETTINGS_FILE). Returns them all."""
        for key, value in changes.items():
            if key in TUNING:
                self.tune[key] = float(value)
        self.settings["tune"] = {k: v for k, v in self.tune.items() if v != TUNING[k]}
        self._save()
        return dict(self.tune)

    # ----- Home Assistant -----

    async def _state(self, entity: str) -> str:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
                async with http.get(f"{ha_agent.HA_API}/states/{entity}", headers=ha_agent._headers()) as r:
                    if r.status == 404:
                        return "missing"
                    if r.status != 200:
                        return "unknown"
                    return str((await r.json()).get("state"))
        except Exception:
            return "unknown"

    async def _service(self, domain: str, service: str, entity: str) -> bool:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                async with http.post(f"{ha_agent.HA_API}/services/{domain}/{service}", json={"entity_id": entity},
                                     headers=ha_agent._headers()) as r:
                    return r.status < 300
        except Exception as e:
            logger.warning(f"👁️ {domain}.{service} on {entity} failed: {e!r}")
            return False

    async def _find_person_sensor(self) -> str:
        """The camera's person detection, if Home Assistant has one next to its camera entity."""
        stem = re.sub(r"_(main|minor|sub|hd|sd)?_?(stream|profile_?\d*)$|_(main|minor|sub|hd|sd)$", "",
                      self.entity.split(".", 1)[-1])
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                async with http.get(f"{ha_agent.HA_API}/states", headers=ha_agent._headers()) as r:
                    states = await r.json() if r.status == 200 else []
        except Exception:
            states = []
        found = sorted(s["entity_id"] for s in states if isinstance(s, dict)
                       and str(s.get("entity_id", "")).startswith("binary_sensor.")
                       and stem and stem in s["entity_id"] and re.search(r"person|people|human", s["entity_id"]))
        return found[0] if found else ""

    async def switch_on(self, now: bool = False) -> bool:
        if now or time.monotonic() - self._switch_read >= SWITCH_EVERY_S:
            self._switch_state, self._switch_read = await self._state(self.switch), time.monotonic()
        return self._switch_state == "on"

    async def _set_hidden(self, hidden: bool) -> None:
        """The lens tucked away or out (privacy switch), if there is one."""
        if not self.privacy or self._hidden is hidden:
            return
        if await self._service("switch" if self.privacy.startswith("switch.") else "homeassistant",
                               "turn_on" if hidden else "turn_off", self.privacy):
            self._hidden = hidden
            logger.info(f"👁️ her eyes {'closed (lens hidden)' if hidden else 'open (lens out)'}")
            if self.turning is not None:
                self.turning.pan = self.turning.tilt = None   # (where it points after that isn't known)
            if not hidden:
                await asyncio.sleep(LENS_S)   # (the lens comes out)

    # ----- keeping them open while needed -----

    async def _mind(self) -> None:
        while True:
            try:
                await self._mind_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"👁️ minding her eyes failed: {e!r}")
            await asyncio.sleep(1)

    async def _mind_once(self) -> None:
        now = time.monotonic()
        active = self._active()
        if active and not self._was_active:
            self._opened_at, self._wander_at, self._back_due, self._quiet_warned = now, 0.0, 0.0, False
        self._was_active = active
        if self.person and not self.watching and await self.switch_on():   # (switched off: nothing noted either)
            await self._read_person(now, active)
        wanted = (active or now < self._until or self.watching) and await self.switch_on()
        if wanted:
            if not self.feed.running:
                await self._set_hidden(False)
                self.feed.start()
                logger.info("👁️ her eyes are open" + (" (active mode)" if active else ""))
            if active and not self.watching:
                await self._maybe_look(now)
                self._maybe_back(now)
        elif self.feed.running or self.feed.wanted:
            await self.feed.stop()
            self._seen, self._big = None, 0
            logger.info("👁️ her eyes are closed")
            await self._set_hidden(True)
        elif self.privacy and self._hidden is None:   # (at startup: closed until they're wanted)
            await self._set_hidden(True)

    async def _maybe_look(self, now: float) -> None:
        """Between turns in active mode: something happened in view, and she hasn't had the
        view for the gap → a look of her own. Nothing happening, and quiet for a while → now
        and then a look somewhere else in the room (_wander)."""
        frame = self.feed.latest()
        if frame is None:
            return
        score = change(frame.thumb, self._seen.thumb if self._seen else None)
        self._big = self._big + 1 if score > BIG else 0
        appeared = now - self._person_at <= PERSON_KEEP_S
        why = "person" if appeared else "change" if self._big >= BIG_FRAMES else ""
        if (self._looking or self.on_look is None or self._lock.locked() or self._turning_now()
                or now - self._opened_at < FIRST_LOOK_S or not self._free()):
            return
        if why and score >= SAME and now - self._seen_at >= self.gap_s:
            look = self._look_of_her_own(frame, why)
        elif self._wander_due(now):
            look = self._wander()
        else:
            return
        self._looking = True
        if self._ready is not None and not await self._ready():   # (her direct brain is off: nobody to look)
            look.close()
            self._looking = False
            self._seen_at = now - self.gap_s + 30   # (try again in half a minute at the soonest)
            self._wander_at = max(self._wander_at, now + 60)
            return
        asyncio.create_task(look)

    async def _look_of_her_own(self, frame: Frame, why: str, where: str = "") -> None:
        """A quiet glance first (_glance). Nothing caught her eye: that's all. Something off the
        middle: the camera turns to put it in the middle. Then her turn, with the view (and a
        close-up of its middle when she glanced), to say something or nothing. No glance to be
        had: her turn with this picture, as before, and she may turn first (TURN_FIRST)."""
        why_text = LOOK_WHY[why].format(where=where or "somewhere else")
        result, glanced, turned_away = "failed", "", why == "wander"
        try:
            at = await self._glance(frame, why_text)
            if at == "nothing":
                result = "nothing caught her eye"
                self._saw(frame)
                self._big, self._person_at = 0, -1e9
                return
            if at not in (None, "here"):
                if await self._centre_on(at):
                    turned_away = True
                    glanced = f" At a glance you wanted a proper look at {at.upper()}, so the camera turned to put it in the middle."
                    frame = self.feed.latest() or await self.feed.next_after(time.monotonic()) or frame
                else:
                    glanced = f" At a glance you wanted a proper look at {at.upper()}, in the middle already."
            elif at == "here":
                glanced = " At a glance you wanted a proper look at the middle."
            pictures, said = await self._look_pictures(frame, close=at is not None)
            text = LOOK_PROMPT.format(why=why_text, glanced=glanced, pictures=said,
                                      turn_first="" if at is not None else TURN_FIRST)
            self._given(frame)
            result = await self.on_look(text, pictures)
        except Exception as e:
            logger.warning(f"👁️ her look failed: {e!r}")
            result = "failed"
        finally:
            self._looking = False
            if turned_away:
                self._back_due = time.monotonic() + BACK_AFTER_S
            logger.info(f"👁️ a look of her own ({why}): {result}")
        if result.startswith("ok") or result == "quiet":
            self._saw(frame)
            self._big, self._person_at = 0, -1e9
            if self._given_at <= frame.at:   # (else she turned and has a newer picture, shown already)
                from app.cameras import CAMERAS   # (late: cameras is heavier, and not needed before)
                await CAMERAS.note_seen("webcam", [frame.jpeg])
        elif result != "nothing caught her eye":
            self._seen_at = time.monotonic() - self.gap_s + 30   # (busy: try again in half a minute at the soonest)

    async def _glance(self, frame: Frame, why: str) -> str | None:
        """Her quiet glance (on_glance): "nothing", "here" (the middle), a square, or None when
        there's no glance to be had."""
        if self.on_glance is None:
            return None
        view = " ".join(filter(None, [self.facing(), self.in_view()]))
        text = GLANCE_PROMPT.format(why=why, view=view + " " if view else "")
        try:
            at = await asyncio.wait_for(self.on_glance(text, await asyncio.to_thread(with_grid, frame.jpeg)), 90)
        except Exception as e:
            logger.warning(f"👁️ her glance failed: {e!r}")
            return None
        if at is None:
            return None
        at = str(at).strip()
        if at.lower() in ("", "nothing", "none", "no"):
            return "nothing"
        if area(at) is None or at.lower() in ("here", "middle"):
            return "here"
        return at

    async def _centre_on(self, at: str) -> bool:
        """The camera turns to put that square of the picture she glanced at in the middle.
        True when it turned."""
        turning, t, box = self.turning, self.tune, area(at)
        if turning is None or not turning.by_camera or not turning.known or self.watching or box is None:
            return False
        off = ((box[0] + box[2]) / 2 - 0.5, 0.5 - (box[1] + box[3]) / 2)
        if max(map(abs, off)) <= CENTRE_OFF:
            return False
        pan, tilt = turning.room(off[0] * t["h_fov"], off[1] * t["v_fov"])
        if abs(pan) < 2 and abs(tilt) < 2:
            return False
        await self._centre(pan, tilt)
        return True

    async def _look_pictures(self, frame: Frame, close: bool) -> tuple[list[bytes], str]:
        """The pictures for a look of her own, and what they are: the two from before it when
        something's moving, the view with the grid, and (close) a close-up of its middle."""
        before = await asyncio.to_thread(self._before, frame)
        self._look_picture = await asyncio.to_thread(with_grid, frame.jpeg)
        pictures, said = before + [self._look_picture], []
        if before:
            said.append(BEFORE_WORDS)
        said.append("The picture with the grid is what's in front of you now.")
        said += [self.facing(), self.in_view()]
        if close:
            full = await full_picture(self.full_url)
            if full is not None:
                jpeg, times = await asyncio.to_thread(close_up, full, MIDDLE)
                pictures.append(jpeg)
                said.append(f"The last picture is a close-up of its middle, about {times:.0f}x closer.")
        return pictures, " ".join(filter(None, said))

    def _before(self, frame: Frame) -> list[bytes]:
        """Two smaller pictures from BEFORE_S seconds before this one, when something in it is
        moving and the camera hasn't turned since. Else none."""
        moved_at = self.turning.moved_at if self.turning is not None else -1e9
        earlier = [self.feed.near(frame.at - s) for s in BEFORE_S]
        if any(old is None or old.at <= moved_at for old in earlier) or self._lock.locked() or self._turning_now():
            return []
        score = max(change(frame.thumb, old.thumb) for old in earlier)
        if score < self.tune["moved"]:
            return []
        logger.info(f"👁️ moving in view ({score:.2f}): the two pictures before it go with it")
        return [_scaled(old.jpeg, BEFORE_WIDTH) for old in earlier]

    def _turning_now(self) -> bool:
        return self._gaze is not None and not self._gaze.done()

    # ----- looking about, and keeping Espen in view -----

    def _wander_due(self, now: float) -> bool:
        turning = self.turning
        if self.wander_min <= 0 or turning is None or not turning.by_camera or not turning.known:
            return False
        if not self._wander_at:
            self._wander_at = now + self._wander_gap()
            return False
        return now >= self._wander_at and now - self._seen_at >= WANDER_QUIET_S

    def _wander_gap(self) -> float:
        return self.wander_min * 60 * random.uniform(1 - WANDER_SPREAD, 1 + WANDER_SPREAD)

    def _wander_target(self) -> tuple[str, float, float] | None:
        """Where to look about: of her places away from where it points (not in a wall), the
        one she looked at longest ago; without any, somewhere in the open part of the room.
        (name or "", pan, raw tilt)."""
        turning, level = self.turning, self.tune["level_tilt"]
        limit = turning._limits()[0]
        places = [(self._looked_at.get(name, 0.0), random.random(), name, at[0], at[1] + level)
                  for name, at in self.views.items()
                  if abs(at[0] - turning.pan) >= WANDER_AWAY_DEG and abs(at[0]) <= limit
                  and wall_at(at[0], self.walls) is None]
        if places:
            _, _, name, pan, tilt = min(places)
            return name, pan, tilt
        open_ = [pan for pan in sweep(self.walls, limit) if abs(pan - turning.pan) >= WANDER_AWAY_DEG]
        return ("", random.choice(open_), level) if open_ else None

    async def _wander(self) -> None:
        """A look somewhere else in the room, now and then when it's quiet."""
        self._wander_at = time.monotonic() + self._wander_gap()
        target = self._wander_target()
        if target is None:
            self._looking = False
            return
        name, pan, tilt = target
        if not await self._turn_to(pan, tilt, f"to look about ({name or direction(pan, 0)})"):
            self._looking = False
            return
        frame = self.feed.latest()
        if frame is None or frame.at <= self.turning.moved_at:
            frame = await self.feed.next_after(time.monotonic())
        if frame is None:
            self._looking = False
            return
        if name:
            self._looked_at[name] = time.monotonic()
        await self._look_of_her_own(frame, "wander", name or direction(pan, tilt - self.tune["level_tilt"]))

    async def _turn_to(self, pan: float, tilt: float, why: str) -> bool:
        """Turns the camera to (pan, raw tilt) for a look about or back to Espen. True when it did."""
        try:
            async with self._lock:
                start = (self.turning.pan, self.turning.tilt)
                await self.turning.to(pan, tilt)
                moved = (self.turning.pan - start[0], self.turning.tilt - start[1])
                self._moves.append((time.monotonic(), moved[0], moved[1]))
                frame = await self.feed.next_after(time.monotonic())
                if frame is not None:
                    self._seen, self._big = frame, 0   # (its own turn isn't something happening in view)
                logger.info(f"👁️ the camera turns {why} ({turned_words(*moved)})")
                return True
        except Exception as e:
            logger.warning(f"👁️ the camera couldn't turn {why}: {onvif_ptz.redact(str(e))}")
            return False

    async def _read_person(self, now: float, active: bool) -> None:
        """The camera's person sensor, every PERSON_EVERY_S, in active mode or not: when it
        notices somebody, that's where somebody is (_note_person), so the camera knows where to
        turn back to before active mode is even on."""
        if now - self._person_read < PERSON_EVERY_S:
            return
        state, self._person_read = await self._state(self.person), now
        if state == "on" and self._person_on is False:
            self._person_at = now
        if state == "on":
            self.person_on_at, self._person_mono = time.time(), now
        self._person_on = state == "on" if state in ("on", "off") else self._person_on
        turning = self.turning
        if self._person_on and turning is not None:
            if turning.by_camera and now - self._pos_read >= 60 and not self._lock.locked():
                self._pos_read = now
                try:
                    await turning.refresh()   # (it may have been turned some other way: the Tapo app)
                except Exception:
                    pass
            self._note_person(now)
        if (active and not self._quiet_warned
                and now - max(self._opened_at, self._person_mono) > QUIET_SENSOR_S):
            self._quiet_warned = True
            logger.warning(f"👁️ the camera's person sensor ({self.person}) hasn't noticed anybody in "
                           f"{QUIET_SENSOR_S / 60:.0f} min of active mode. If somebody was in view, its detections "
                           "aren't reaching Home Assistant (reloading HA's ONVIF integration fixed that on 2026-12-18).")

    def _note_person(self, now: float) -> None:
        """The person sensor notices somebody: where the camera points is where somebody is,
        once it has been still a moment."""
        turning = self.turning
        if (turning is None or not turning.known or self.watching or self._lock.locked() or self._turning_now()
                or now - turning.moved_at < SEEN_STILL_S):
            return
        here = [round(turning.pan, 1), round(turning.tilt, 1)]
        self.person_seen_at = time.time()
        if self.person_seen is None or max(abs(a - b) for a, b in zip(here, self.person_seen)) >= 2:
            self.person_seen = here
            self.settings["person_seen"], self.settings["person_seen_at"] = here, round(self.person_seen_at)
            self._save()

    def _back_ok(self, now: float) -> bool:
        """Whether the camera should turn back to where somebody was last noticed: it can, it's
        wanted, nobody is noticed now, it points well away from there, and she hasn't just
        turned it somewhere herself."""
        turning, seen = self.turning, self.person_seen
        return (self.keep_in_view and seen is not None and turning is not None and turning.by_camera
                and turning.known and not self.watching and self.feed.running and self._switch_state == "on"
                and not self._person_on and not self._lock.locked() and not self._turning_now() and not self._looking
                and now - self._chose_at >= HOLD_S
                and max(abs(turning.pan - seen[0]), abs(turning.tilt - seen[1])) > BACK_MIN_DEG)

    def _turn_back(self, why: str) -> None:
        self._back_due = 0.0
        self._gaze = asyncio.create_task(self._turn_to(*self.person_seen, f"back to where somebody was last noticed ({why})"))
        self._gaze_wait, self._gaze_why = BACK_WAIT_S, "back to where somebody was last noticed"

    def he_talks(self) -> None:
        """Espen began talking (active mode): when the camera sees nobody and points away from
        where somebody was last noticed, it turns back there now, so her picture has him in it."""
        if self._active() and self._back_ok(time.monotonic()):
            self._turn_back("he talks")

    def _maybe_back(self, now: float) -> None:
        """After a look of her own somewhere else: back to where somebody was last noticed."""
        if not self._back_due or now < self._back_due:
            return
        if self._looking or self._lock.locked() or self._turning_now() or not self._free():
            return   # (later, when it's quiet)
        self._back_due = 0.0
        if self._back_ok(now):
            self._turn_back("after her look")

    def last_noticed(self) -> str:
        """Where somebody was last noticed, when that's out of view now: for her pictures."""
        turning, seen = self.turning, self.person_seen
        if (seen is None or turning is None or not turning.known or self._person_on
                or abs(turning.pan - seen[0]) <= self.tune["h_fov"] / 2):
            return ""
        level = self.tune["level_tilt"]
        near = min(self.views.items(), key=lambda kv: abs(kv[1][0] - seen[0]), default=None)
        where = (near[0] if near and abs(near[1][0] - seen[0]) <= NEAR_VIEW_DEG
                 else direction(seen[0], seen[1] - level))
        minutes = (time.time() - self.person_seen_at) / 60 if self.person_seen_at else None
        ago = ("" if minutes is None else ", just now" if minutes < 1 else f", {minutes:.0f} min ago" if minutes < 90
               else f", {minutes / 60:.0f} h ago")
        return f"The camera last noticed somebody at {where}{ago}."

    def _saw(self, frame: Frame | None) -> None:
        if (frame is not None and (not self._moves or frame.at >= self._moves[-1][0])
                and (self._seen is None or frame.at >= self._seen.at)):   # (never back to an older view)
            self._seen, self._big = frame, 0   # (changes count from what she's seen)
        self._seen_at = time.monotonic()

    def _given(self, frame: Frame) -> None:
        """She's been given this whole picture: squares she names mean it from now on."""
        self._given_at = max(self._given_at, frame.at)

    def _since_given(self) -> tuple[float, float]:
        """How far the camera has turned (following her looks) since the last whole picture
        she was given."""
        moves = [(pan, tilt) for at, pan, tilt in self._moves if at > self._given_at]
        return sum(m[0] for m in moves), sum(m[1] for m in moves)

    def _now_box(self, box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        """A box in her last whole picture → where that is in the camera's picture now."""
        pan, tilt = self._since_given()
        dx, dy = pan / self.tune["h_fov"], tilt / self.tune["v_fov"]
        return (box[0] - dx, box[1] + dy, box[2] - dx, box[3] + dy)

    async def settled(self) -> None:
        """Until the camera has finished following her last close look (at most SETTLE_WAIT_S;
        DRIFT_WAIT_S when it's only drifting)."""
        if self._gaze is not None and not self._gaze.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._gaze), self._gaze_wait)
            except (asyncio.TimeoutError, Exception):
                pass

    # ----- what each of her turns gets (claude_brain.py) -----

    def for_turn(self, fresh: bool = False) -> tuple[str, list[bytes], tuple | None]:
        """(words, pictures, a mark for told()) for her next turn: in active mode, what's in
        front of her, or that nothing has changed. fresh: she needs the picture anyway (a new
        conversation, or her last one has left it)."""
        if not self.configured or not self._active() or self.watching:   # (watching: the film's pictures come instead)
            return "", [], None
        if self._switch_state != "on":
            if self._closed_told or self._switch_state != "off":   # (not read yet, or unreadable: nothing to say)
                return "", [], None
            return f"({CLOSED})", [], ("closed",)
        if self._turning_now():
            return f"(Your eyes: the camera is still turning {self._gaze_why}.)", [], None
        frame = self.feed.latest()
        if frame is None:
            return "", [], None
        before = self._before(frame)   # (something moving: the two pictures before it, too)
        followed = self._since_given() != (0.0, 0.0)   # (the camera has turned since her last picture)
        if (not fresh and not followed and not before and self._seen is not None
                and change(frame.thumb, self._seen.thumb) < SAME):
            return f"(Your eyes: nothing has changed in front of you since your last picture. {self.facing()})", [], ("same",)
        places = self.in_view()
        text = " ".join(filter(None, [
            "(Your eyes, now:", self.facing(), places, self.last_noticed(),
            BEFORE_WORDS if before else "",
            "Letters along the top, numbers down the side, for pointing ([eyes C3]"
            + (f", or a place like [eyes {next(iter(self.views))}]," if self.views else "")
            + " in your reply turns the camera there while you talk)."]))
        if fresh and (self.views or self.walls):
            text += " " + (self.walls_text() if places else self.views_text())
        self._given(frame)
        return text + ")", before + [with_grid(frame.jpeg)], ("seen", frame)

    def told(self, mark: tuple | None) -> None:
        """Her turn with for_turn()'s part went through."""
        if not mark:
            return
        self._closed_told = mark[0] == "closed"
        if mark[0] == "seen":
            self._saw(mark[1])
        elif mark[0] == "same":
            self._saw(None)

    def facing(self) -> str:
        if self.turning is None:
            return ""
        if not self.turning.known:
            return "Which way you're facing isn't known yet (it is after you turn to a view or look around)."
        pan, tilt = self.turning.pan, self.turning.tilt - self.tune["level_tilt"]
        ends = self.turning.at_ends()
        tail = f" ({', '.join(ends)})" if ends else ""
        near = min(self.views.items(), key=lambda kv: abs(kv[1][0] - pan) + abs(kv[1][1] - tilt), default=None)
        if near and abs(near[1][0] - pan) <= NEAR_VIEW_DEG and abs(near[1][1] - tilt) <= NEAR_VIEW_DEG:
            return f"You're facing {near[0]}{tail}."
        return f"You're facing {direction(pan, tilt)}{tail}."

    def views_text(self) -> str:
        text = ("Your places: " + ", ".join(f"{name} ({direction(*at)})" for name, at in self.views.items()) + "."
                if self.views else "No places saved yet.")
        return text + (" " + self.walls_text() if self.walls else "")

    def walls_text(self) -> str:
        if not self.walls:
            return ""
        return ("Walls (nothing to see there, and the camera never stops facing them): "
                + ", ".join(wall_words(wall) for wall in self.walls) + ".")

    def in_view(self) -> str:
        """Her places in the picture she's given now (in which square), and which way the rest are."""
        turning = self.turning
        if turning is None or not turning.known or not self.views or self.watching:
            return ""
        return places_text(turning.pan, turning.tilt - self.tune["level_tilt"], self.views, self.tune)

    # ----- her eyes tool (claude_brain.py) -----

    async def use(self, arguments: dict) -> Seen:
        do = str(arguments.get("do") or "look")
        if not self.configured:
            return Seen("Your eyes aren't set up.", [])
        if not await self.switch_on(now=True):
            return Seen(CLOSED, [])
        if do in ("turn", "look_around", "save_view", "realign") and self.turning is None:
            return Seen("Your eyes can't turn: the add-on doesn't know the camera's entity.", [])
        if do in ("turn", "look_around") and self.watching:
            return Seen("While you're watching the film together, the camera stays on the TV. You can still look "
                        "and zoom.", [])
        async with self._lock:
            self._until = time.monotonic() + LINGER_S
            if do in ("turn", "look_around"):
                self._chose_at, self._back_due = time.monotonic(), 0.0   # (hers: not undone by keeping Espen in view)
            try:
                return await self._use(do, arguments)
            except (onvif_ptz.OnvifError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"👁️ her eyes couldn't {do}: {onvif_ptz.redact(str(e))}")
                return Seen(f"Your eyes couldn't do that just now ({onvif_ptz.redact(str(e))[:160]}).", [])

    async def _use(self, do: str, arguments: dict) -> Seen:
        if self.turning is not None:
            await self.turning.refresh()   # (where it points, if the camera can say)
        if do == "save_view":
            return self._save_view(str(arguments.get("name") or ""))
        if do == "forget_view":
            return self._forget_view(str(arguments.get("name") or ""))
        if do == "moved":
            return Seen(self.set_aside() + " Look around, then name the places again with save_view (as Espen "
                        "tells you, or as you recognise them). He marks the walls again on the camera page.", [])
        if do == "realign":
            return self._realign(str(arguments.get("name") or ""), str(arguments.get("at") or ""))
        if not await self._open():
            return Seen("Your eyes didn't open: no picture came from the camera.", [])
        if do == "zoom":
            return await self._zoom(str(arguments.get("at") or ""))
        if do == "turn":
            return await self._turn(str(arguments.get("to") or ""), str(arguments.get("at") or ""))
        if do == "look_around":
            return await self._look_around()
        return await self._look()

    async def _open(self) -> bool:
        """The stream on (and the lens out) for a look; True once a picture has come."""
        if not self.feed.running:
            await self._set_hidden(False)
            self.feed.start()
        return self.feed.latest() is not None or await self.feed.next_after(0) is not None

    async def _look(self, said: str = "") -> Seen:
        frame = self.feed.latest() or await self.feed.next_after(time.monotonic())
        if frame is None:
            return Seen("No picture came from the camera.", [])
        logger.info("👁️ she looks")
        self._given(frame)
        glance = GLANCE if self.turning is not None and not self.watching else ""
        return Seen(" ".join(filter(None, [said, "What's in front of you now.", self.facing(), self.in_view(), glance])),
                    [with_grid(frame.jpeg)], frame)

    async def _zoom(self, at: str) -> Seen:
        box = area(at)
        if box is None:
            return Seen("Say which square to zoom in on, like 'C3', or a range like 'B2-D4'.", [])
        now = self._now_box(box)
        box = (max(0.0, now[0]), max(0.0, now[1]), min(1.0, now[2]), min(1.0, now[3]))
        if box[2] - box[0] < 0.03 or box[3] - box[1] < 0.03:
            return Seen(f"{at.upper()} of your last picture is out of view now: the camera has turned to follow your "
                        f"last close look. Look, or turn with at = {at.upper()}, first.", [])
        full = await full_picture(self.full_url)
        source, note = full, ""
        if full is None:   # (the full stream didn't answer: the small picture, blurrier)
            frame = self.feed.latest()
            if frame is None:
                return Seen("No picture came from the camera.", [])
            source, note = frame.jpeg, " (from the small picture: the full one didn't come, so it's blurry)"
        jpeg, times = await asyncio.to_thread(close_up, source, box)
        logger.info(f"👁️ she zooms in on {at.upper()} ({times:.1f}x)")
        follow = self._follow(box)
        return Seen(f"Close-up of {at.upper()}, about {times:.0f}x closer than your whole view{note}.{follow}", [jpeg])

    def _follow(self, box: tuple[float, float, float, float]) -> str:
        """After a close look off the middle: the camera turns to put it in the middle (in the
        background), as eyes follow what they look at. Only through the camera's own ONVIF
        (quick, and it says where it points). Returns what she's told about it."""
        turning, t = self.turning, self.tune
        if turning is None or not turning.by_camera or not turning.known or self.watching:
            return ""
        cx, cy = (box[0] + box[2]) / 2 - 0.5, (box[1] + box[3]) / 2 - 0.5
        asked = (cx * t["h_fov"] if abs(cx) > CENTRE_OFF else 0.0, -cy * t["v_fov"] if abs(cy) > CENTRE_OFF else 0.0)
        if asked == (0.0, 0.0):
            return ""
        pan, tilt = turning.room(*asked)
        note = wall_note(turning.last_wall) if turning.last_wall else limit_note(asked, (pan, tilt), " to put it in the middle")
        if abs(pan) < 2 and abs(tilt) < 2:
            return note
        self._gaze, self._gaze_wait = asyncio.create_task(self._centre(pan, tilt)), SETTLE_WAIT_S
        self._gaze_why = "to what you looked at last"
        return (f" The camera is turning {turned_words(pan, tilt)} to put it in the middle of your view.{note} "
                "Squares you name still mean your last whole picture until you get a new one.")

    def drift(self, where: str) -> bool:
        """Her eyes wander while she talks ("[eyes C3]" in her reply): the camera turns to
        that square of her last picture, or a saved view, in the background. Quietly nothing
        when it can't, has only just drifted, or is busy. True when it turns."""
        now, turning = time.monotonic(), self.turning
        if (turning is None or not turning.by_camera or not turning.known or not self.feed.running or self.watching
                or self._switch_state != "on" or self._lock.locked() or now - self._drifted_at < DRIFT_GAP_S
                or (self._gaze is not None and not self._gaze.done())):
            return False
        box, view = area(where), self._view(where)
        if box is not None:
            self._follow(self._now_box(box))
        elif view is not None:
            pan, tilt = self.views[view]
            pan, tilt = turning.room(pan - turning.pan, tilt + self.tune["level_tilt"] - turning.tilt)
            if abs(pan) >= 2 or abs(tilt) >= 2:
                self._gaze = asyncio.create_task(self._centre(pan, tilt))
        if self._gaze is None or self._gaze.done():   # (in the middle already, or as far as it goes)
            return False
        self._gaze_wait, self._drifted_at, self._chose_at = DRIFT_WAIT_S, now, now
        self._gaze_why = "to what you looked at last"
        label = where.upper() if box is not None else view
        logger.info(f"👁️ her eyes drift to {label}")
        if self._active() and self.on_look is not None and now - self._second_at >= SECOND_LOOK_GAP_S:
            self._second_at = now
            asyncio.create_task(self._second_look(self._gaze, label))
        return True

    async def _second_look(self, gaze: asyncio.Task, where: str) -> None:
        """After her eyes drifted while she talked: once the camera is there and she's done (and
        nobody else is talking), a turn of her own with that view and a close-up of its middle,
        to add something or nothing."""
        try:
            await asyncio.wait_for(asyncio.shield(gaze), SETTLE_WAIT_S + 5)
        except (asyncio.TimeoutError, Exception):
            return
        until = time.monotonic() + SECOND_LOOK_WAIT_S
        await asyncio.sleep(1.0)   # (her reply is still being spoken when the camera gets there, usually)
        while not self._free() or self._looking or self._lock.locked() or self._turning_now():
            if time.monotonic() > until or not self._active():
                logger.info("👁️ no second look: she or he went on talking")
                return
            await asyncio.sleep(0.5)
        if self._given_at > self._drifted_at:   # (a turn of hers came meanwhile, with that view)
            return
        frame = self.feed.latest()
        if frame is None:
            return
        self._looking = True
        try:
            pictures, said = await self._look_pictures(frame, close=True)
            self._given(frame)
            result = await self.on_look(SECOND_LOOK_PROMPT.format(where=where, pictures=said), pictures)
        except Exception as e:
            logger.warning(f"👁️ her second look failed: {e!r}")
            result = "failed"
        finally:
            self._looking = False
        if result.startswith("ok") or result == "quiet":
            self._saw(frame)
        logger.info(f"👁️ a second look at {where}: {result}")

    async def _centre(self, pan: float, tilt: float) -> None:
        try:
            async with self._lock:
                moved = await self.turning.by(pan, tilt)
                self._moves.append((time.monotonic(), moved[0], moved[1]))
                frame = await self.feed.next_after(time.monotonic())
                if frame is not None:
                    self._seen, self._big = frame, 0   # (her own turn isn't something happening in view)
                logger.info(f"👁️ the camera follows her look ({turned_words(*moved)})")
        except Exception as e:
            logger.warning(f"👁️ the camera couldn't follow her look: {onvif_ptz.redact(str(e))}")

    async def _turn(self, to: str, at: str) -> Seen:
        turning, t = self.turning, self.tune
        target, said = None, ""
        box = area(at) if at else None
        words = to.strip().lower()
        if box is not None:   # centre that square (of her last picture)
            box = self._now_box(box)
            off = ((box[0] + box[2]) / 2 - 0.5, 0.5 - (box[1] + box[3]) / 2)
            if max(map(abs, off)) <= CENTRE_OFF:   # (in the middle already: not worth the motor)
                return await self._look_after_turn(f"{at.upper()} is in the middle already.")
            asked = (off[0] * t["h_fov"], off[1] * t["v_fov"])
            moved = await turning.by(*asked)
            said = (f"Turned to centre {at.upper()} ({turned_words(*moved)})." if max(map(abs, moved)) >= 1
                    else "The camera didn't move.") + (wall_note(turning.last_wall) if turning.last_wall
                                                       else limit_note(asked, moved))
        elif words in ("home", "back", "back home") or self._view(words):
            name = "home" if words in ("back", "back home") else words
            name = self._view(name) or name
            if name in self.views:
                pan, tilt = self.views[name]
            elif name == "home":
                pan, tilt = 0.0, 0.0
            else:
                return Seen(f"There's no saved view called {to}. {self.views_text()}", [])
            target = (pan, tilt + t["level_tilt"])
            calibrated = turning.known
            await turning.to(*target)
            said = (f"Turned to {name}." + ("" if calibrated else " (The camera found its stops first.)")
                    + (wall_note(turning.last_wall) if turning.last_wall else ""))
        else:
            moves = re.findall(r"(left|right|up|down)\s*(\d+(?:\.\d+)?)?", words)
            if not moves:
                start = f"There's no saved view called {to.strip()}. " if words else ""
                return Seen(start + "Say where to turn: a saved view, 'home', a direction like 'left 40' or 'up 15', "
                            "or a square to centre with at. " + self.views_text(), [])
            pan = sum((float(n) if n else STEP[w]) * (-1 if w == "left" else 1) for w, n in moves if w in ("left", "right"))
            tilt = sum((float(n) if n else STEP[w]) * (1 if w == "up" else -1) for w, n in moves if w in ("up", "down"))
            moved = await turning.by(pan, tilt)
            said = (f"Turned {turned_words(*moved)}." if max(map(abs, moved)) >= 1
                    else "The camera didn't move.") + (wall_note(turning.last_wall) if turning.last_wall
                                                       else limit_note((pan, tilt), moved))
        logger.info(f"👁️ she turns ({said})")
        seen = await self._look_after_turn(said)
        return seen

    async def _look_after_turn(self, said: str) -> Seen:
        frame = await self.feed.next_after(time.monotonic())
        if frame is None:
            return Seen(said + " No picture came after that.", [])
        from app.cameras import CAMERAS
        await CAMERAS.note_seen("webcam", [frame.jpeg])
        self._given(frame)
        return Seen(" ".join(filter(None, [said, "What's in front of you now.", self.facing(), self.in_view()])),
                    [with_grid(frame.jpeg)], frame)

    async def _look_around(self) -> Seen:
        turning, t = self.turning, self.tune
        before = (turning.pan, turning.tilt) if turning.known else None
        logger.info("👁️ she looks around")
        await turning.calibrate()
        tilt = before[1] if before else t["level_tilt"]
        directions = sweep(self.walls, turning._limits()[0])
        if not directions:
            return Seen("Everywhere the camera turns is marked as wall, so there's nothing to look around at.", [])
        tiles = []
        for pan in directions:
            await turning.to(pan, tilt)
            frame = await self.feed.next_after(time.monotonic())
            label = direction(pan, 0) + "".join(f" ({n})" for n, at in self.views.items() if abs(at[0] - pan) <= 30)
            tiles.append((label, frame.jpeg if frame else b""))
        home = self.views.get("home", [0.0, 0.0])
        back = before or (home[0], home[1] + t["level_tilt"])
        await turning.to(back[0], back[1])
        picture = await asyncio.to_thread(sheet, tiles)
        from app.cameras import CAMERAS
        await CAMERAS.note_seen("webcam", [picture])
        names = ", ".join(label.split(" (")[0] for label, _ in tiles)
        return Seen(f"You looked all round the room. Left to right, top row then bottom: {names}. You've turned back "
                    f"since; turn to one with to = its direction, e.g. 'left 90'. {self.views_text()}", [picture])

    # ----- watching a film together on the TV (watch_room.py) -----

    async def film(self, on: bool, view: list[float] | None = None) -> str:
        """Watching the TV through this camera starts (turned to view, raw degrees, and kept
        there) or stops. Returns a problem she or Espen can be told, or ""."""
        if not on:
            self.watching = False
            self._until = time.monotonic() + LINGER_S
            return ""
        if not self.configured:
            return "The room camera isn't set up (lola_eyes_rtsp)."
        if not await self.switch_on(now=True):
            return f"The room camera is switched off ({self.switch}), so she can't watch the TV."
        async with self._lock:
            self.watching = True
            try:
                if view is not None and self.turning is not None:
                    await self.turning.refresh()
                    await self.turning.to(float(view[0]), float(view[1]), walls=False)
                if not await self._open():
                    self.watching = False
                    return "No picture came from the room camera."
            except (onvif_ptz.OnvifError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.watching = False
                logger.warning(f"👁️ the camera couldn't turn to the TV: {onvif_ptz.redact(str(e))}")
                return f"The room camera couldn't turn to the TV ({onvif_ptz.redact(str(e))[:160]})."
        logger.info("👁️ on the TV for watching together")
        return ""

    async def position(self) -> list[float] | None:
        """Where the camera points now (raw degrees: pan, tilt), if known."""
        if self.turning is None:
            return None
        await self.turning.refresh()
        if not self.turning.known:
            return None
        return [round(self.turning.pan, 1), round(self.turning.tilt, 1)]

    async def page_turn(self, pan: float, tilt: float) -> dict:
        """The camera page turns the camera by this much (pointing it at the TV)."""
        if self.turning is None:
            return {"ok": False, "message": "The room camera can't turn."}
        if not await self.switch_on(now=True):
            return {"ok": False, "message": f"The room camera is switched off ({self.switch})."}
        async with self._lock:
            self._until = time.monotonic() + LINGER_S
            self._chose_at, self._back_due = time.monotonic(), 0.0   # (Espen's: not undone by keeping him in view)
            try:
                await self.turning.refresh()
                moved = await self.turning.by(pan, tilt, walls=False)
            except (onvif_ptz.OnvifError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                return {"ok": False, "message": f"It couldn't turn ({onvif_ptz.redact(str(e))[:160]})."}
        note = limit_note((pan, tilt), moved).strip(" ()")
        return {"ok": True, "message": note or f"Turned {turned_words(*moved)}.", "facing": self.facing()}

    async def still(self, width: int | None = 1280) -> tuple[bytes | None, str]:
        """A picture from the camera now, for Espen (the camera page): from its full stream,
        `width` wide (None: as it comes), else the small picture. (bytes or None, problem)."""
        if not self.configured:
            return None, "The room camera isn't set up."
        if not await self.switch_on(now=True):
            return None, f"The room camera is switched off ({self.switch})."
        async with self._lock:
            self._until = time.monotonic() + LINGER_S
            if not await self._open():
                return None, "No picture came from the room camera."
            full = await full_picture(self.full_url)
            frame = self.feed.latest()
        if full is not None:
            return (full if width is None else await asyncio.to_thread(_scaled, full, width)), ""
        if frame is not None:
            return frame.jpeg, ""
        return None, "No picture came from the room camera."

    def _view(self, name: str) -> str | None:
        """A saved view by name, also roughly ("the desk" for "desk")."""
        name = re.sub(r"^(the|my|his|your)\s+", "", name.strip().lower())
        if name in self.views:
            return name
        close = difflib.get_close_matches(name, list(self.views), n=1, cutoff=0.75)
        return close[0] if close else None

    def _save_view(self, name: str) -> Seen:
        name = re.sub(r"^(the|my|his|your)\s+", "", name.strip().lower())[:40]
        if not name:
            return Seen("Give the view a name.", [])
        if not self.turning.known:
            return Seen("You can't save a view yet: which way you're facing isn't known. Turn to 'home' or look "
                        "around first, then save it.", [])
        self.views[name] = [round(self.turning.pan, 1), round(self.turning.tilt - self.tune["level_tilt"], 1)]
        self._save()
        logger.info(f"👁️ she saved a view ({len(self.views)} now)")
        return Seen(f"Saved: {name} is {direction(*self.views[name])}. {self.views_text()}", [])

    def _forget_view(self, name: str) -> Seen:
        found = self._view(name)
        if found is None:
            return Seen(f"There's no saved view called {name}. {self.views_text()}", [])
        del self.views[found]
        self._save()
        return Seen(f"Forgot {found}. {self.views_text()}", [])

    def is_her_look(self, pictures) -> bool:
        """These pictures (a turn's) are a look of her own: the whole view."""
        return self._look_picture is not None and any(p is self._look_picture for p in pictures)

    def note_seen_view(self, seen: Seen) -> None:
        """A look she used her tool for gave her the whole view."""
        if seen.view is not None:
            self._saw(seen.view)

    # ----- her places and walls -----

    def _realign(self, name: str, at: str) -> Seen:
        """Her realign: that place is at this square of her last picture now."""
        found = self._view(name)
        if found is None:
            return Seen(f"There's no place called {name}. {self.views_text()}", [])
        box = area(at)
        if box is None:
            return Seen(f"Say where {found} is in your last picture: a square like 'D3'.", [])
        if not self.turning.known:
            return Seen("Which way the camera faces isn't known yet: look first, then realign.", [])
        box = self._now_box(box)
        here = self.turning.pan + ((box[0] + box[2]) / 2 - 0.5) * self.tune["h_fov"]
        return Seen(f"{found.capitalize()} is at {at.upper()} now. " + self.shift(here - self.views[found][0]), [])

    def shift(self, degrees: float) -> str:
        """The camera was turned where it stands: every place, wall and the TV's direction is
        this many degrees further right now. What changed, in words."""
        degrees = round(degrees, 1)
        if abs(degrees) < 1:
            return "Nothing needed to shift: it's where it was."
        self.views = {name: [round(at[0] + degrees, 1), at[1]] for name, at in self.views.items()}
        self.walls[:] = _walls([[a + degrees, b + degrees] for a, b in self.walls])
        self._save()
        if self.on_shift is not None:
            self.on_shift(degrees)
        limit = self.turning._limits()[0] if self.turning is not None else 180.0
        lost = [name for name, at in self.views.items() if abs(at[0]) > limit]
        logger.info(f"👁️ her places shifted {turned_words(degrees, 0)} ({len(self.views)} places, {len(self.walls)} walls)")
        return (f"Everything shifted {turned_words(degrees, 0)}: the places, the walls and the TV's direction."
                + (f" Out of the camera's reach now: {', '.join(lost)}." if lost else ""))

    def set_aside(self, swap: bool = False) -> str:
        """The camera was moved somewhere else: the places and walls are put aside (any put
        aside before are let go). swap: the ones put aside come back, and these go aside."""
        before = self.settings.get("set_aside") or {}
        if not swap and not self.views and not self.walls:
            return "There are no places or walls to put aside."
        if self.views or self.walls:
            self.settings["set_aside"] = {"at": time.strftime("%d %b %H:%M"), "views": self.views, "walls": list(self.walls)}
        else:   # (swapping with nothing: nothing is put aside)
            self.settings.pop("set_aside", None)
        self.views = dict(before.get("views") or {}) if swap else {}
        self.walls[:] = _walls(before.get("walls")) if swap else []
        self._save()
        logger.info(f"👁️ her places {'swapped with the ones put aside' if swap else 'put aside'}")
        if swap:
            return f"The places and walls from before are back (the newer ones are put aside). {self.views_text()}"
        return "Your places and the walls are put aside (Espen can bring them back on the camera page)."

    def _noticed_for_page(self) -> dict | None:
        """When the camera last noticed somebody, and where it pointed then (for the page)."""
        at = self.person_on_at or self.person_seen_at
        if not at:
            return None
        where = ""
        if self.person_seen is not None:
            seen = self.person_seen
            near = min(self.views.items(), key=lambda kv: abs(kv[1][0] - seen[0]), default=None)
            where = (near[0] if near and abs(near[1][0] - seen[0]) <= NEAR_VIEW_DEG
                     else direction(seen[0], seen[1] - self.tune["level_tilt"]))
        return {"ago_s": round(time.time() - at), "where": where}

    def places_for_page(self) -> dict:
        turning = self.turning
        known = turning is not None and turning.known
        aside = self.settings.get("set_aside") or {}
        return {"turns": turning is not None, "range": turning._limits()[0] if turning is not None else 170.0,
                "h_fov": self.tune["h_fov"], "pan": round(turning.pan, 1) if known else None,
                "places": [{"name": name, "pan": at[0], "tilt": at[1], "words": direction(*at)}
                           for name, at in sorted(self.views.items(), key=lambda kv: kv[1][0])],
                "walls": self.walls, "watching": self.watching,
                "keep_in_view": self.keep_in_view, "wander_minutes": self.wander_min,
                "person_sensor": bool(self.person), "noticed": self._noticed_for_page(),
                "aside": {"at": aside.get("at"), "places": len(aside.get("views") or {}),
                          "walls": len(aside.get("walls") or [])} if aside else None}

    def _page_settings(self, body: dict) -> tuple[bool, str]:
        """Keeping Espen in view, and how often she looks about (the camera page)."""
        said = []
        if "keep_in_view" in body:
            self.keep_in_view = self.settings["keep_in_view"] = bool(body["keep_in_view"])
            if not self.keep_in_view:
                self._back_due = 0.0
            said.append("The camera turns back to where it last noticed somebody when you talk." if self.keep_in_view
                        else "The camera stays where it points when you talk.")
        if "wander_minutes" in body:
            try:
                minutes = float(body["wander_minutes"])
            except (TypeError, ValueError):
                return False, "Say how many minutes between her looks about (0: never)."
            self.wander_min = self.settings["wander_minutes"] = min(max(minutes, 0.0), 120.0)
            self._wander_at = 0.0   # (counted afresh)
            said.append(f"She looks about every {self.wander_min:g} minutes or so in active mode." if self.wander_min
                        else "She doesn't look about on her own.")
        if not said:
            return False, "Nothing to change."
        self._save()
        logger.info(f"👁️ eyes settings: keep in view {self.keep_in_view}, look about every {self.wander_min:g} min")
        return True, " ".join(said)

    async def from_page(self, body: dict) -> tuple[bool, str]:
        """The camera page changes her places and walls. body: {do: save, name} (where it points
        now) | {do: delete, name} | {do: wall, from, to} | {do: delete_wall, index} |
        {do: turn_to, pan} | {do: realign, name} (it faces that place now) | {do: moved} |
        {do: bring_back} | {do: settings, keep_in_view?, wander_minutes?}."""
        do, turning = str(body.get("do") or ""), self.turning
        if turning is None:
            return False, "The room camera can't turn, so it has no places."
        if do == "settings":
            return self._page_settings(body)
        if do in ("save", "realign", "turn_to") and self.watching:
            return False, "You're watching the TV together: the camera stays on the TV until you stop."
        if do == "delete":
            name = str(body.get("name") or "")
            if name not in self.views:
                return False, "There's no such place."
            del self.views[name]
            self._save()
            return True, f"Deleted {name}."
        if do == "wall":
            try:
                a, b = sorted((float(body["from"]), float(body["to"])))
            except (KeyError, TypeError, ValueError):
                return False, "Point at both ends of the wall first."
            if b - a < 1:
                return False, "Both ends are the same direction: turn to the wall's other end first."
            self.walls[:] = _walls(self.walls + [[a, b]])
            self._save()
            return True, f"Wall from {direction(a, 0)} to {direction(b, 0)} saved."
        if do == "delete_wall":
            try:
                del self.walls[int(body.get("index"))]
            except (TypeError, ValueError, IndexError):
                return False, "There's no such wall."
            self._save()
            return True, "Wall deleted."
        if do == "moved":
            said = self.set_aside()
            if not said.startswith("Your"):
                return False, said
            return True, ("Her places and the walls are put aside: you can bring them back here. Name the places "
                          "again (or ask her to look around and name them), mark the walls, and set the TV's "
                          "corners again under Watch together.")
        if do == "bring_back":
            if not self.settings.get("set_aside"):
                return False, "Nothing was put aside."
            return True, self.set_aside(swap=True).replace("Your places", "Her places")
        if not await self.switch_on(now=True):
            return False, f"The room camera is switched off ({self.switch})."
        async with self._lock:
            try:
                await turning.refresh()
                if not turning.known:
                    await turning.calibrate()
                if do == "turn_to":
                    self._until = time.monotonic() + LINGER_S
                    self._chose_at, self._back_due = time.monotonic(), 0.0
                    await turning.to(float(body.get("pan") or 0), turning.tilt, walls=False)
                    return True, f"Facing {direction(turning.pan, turning.tilt - self.tune['level_tilt'])}."
            except (onvif_ptz.OnvifError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                return False, f"It couldn't turn ({onvif_ptz.redact(str(e))[:160]})."
        if not turning.known:
            return False, "Which way the camera faces isn't known."
        name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip().lower()[:40]
        if do == "save":
            if not name:
                return False, "Give the place a name."
            self.views[name] = [round(turning.pan, 1), round(turning.tilt - self.tune["level_tilt"], 1)]
            self._save()
            logger.info(f"👁️ a place saved on the camera page ({len(self.views)} now)")
            return True, f"Saved: {name} is {direction(*self.views[name])}."
        if do == "realign":
            if name not in self.views:
                return False, "Pick one of her places."
            return True, self.shift(turning.pan - self.views[name][0])
        return False, "Nothing to do."

    # ----- checking the camera's numbers (the camera page, for Espen and me) -----

    async def measure(self, opts: dict | None = None) -> dict:
        """Turns the camera a little right and back, then a little up and back, and works out
        from how far the picture moved how far a move turns it. Numbers only (no pictures
        leave this). opts:
          axis: pan | tilt (else both)
          mode: relative (distance, through Home Assistant), continuous (speed, seconds up to
                1, through Home Assistant), direct (distance, a relative move sent to the
                camera itself), absolute (x, y: go there, sent to the camera itself)
          wait: seconds of pictures after each move (1-20); back: false = stay there;
          reverse: true = the other way (left, down).
        Words are ONVIF's own, not pan_sign's: degrees come out negative when the camera has
        them the other way round. The turn is followed picture by picture (frame-to-frame
        shifts added up), so big turns and slow motors are measured too."""
        opts = opts or {}
        if self.turning is None or not await self.switch_on(now=True):
            return {"ok": False, "why": "no camera entity, or the switch is off"}
        axes = [opts["axis"]] if opts.get("axis") in ("pan", "tilt") else ["pan", "tilt"]
        mode = str(opts.get("mode") or "relative")
        distance = min(1.0, max(0.01, float(opts.get("distance", 0.1))))
        speed = min(1.0, max(0.05, float(opts.get("speed", 0.5))))
        seconds = min(1.0, max(0.1, float(opts.get("seconds", 0.5))))   # (Home Assistant's limit)
        wait = min(20.0, max(1.0, float(opts.get("wait", 8))))
        cam = self.cam
        if mode in ("direct", "absolute") and (cam is None or not (cam.ready or await cam.connect())):
            return {"ok": False, "why": "the camera's own ONVIF: " + (cam.problem if cam else "no stream address")}
        async with self._lock:
            self._until = time.monotonic() + LINGER_S
            if not await self._open():
                return {"ok": False, "why": "no picture from the camera"}
            out: dict = {"ok": True, "mode": mode, "tune": dict(self.tune)}
            if mode in ("direct", "absolute"):
                out["position_before"] = await cam.status()
            sign = -1.0 if opts.get("reverse") else 1.0
            for axis in axes:
                word, back = ("RIGHT", "LEFT") if axis == "pan" else ("UP", "DOWN")
                if sign < 0:
                    word, back = back, word
                if mode == "absolute":
                    start = out["position_before"]
                    x, y = float(opts.get("x", 0.0)), float(opts.get("y", 0.0))
                    go, come_back = (lambda: cam.absolute(x, y)), (lambda: cam.absolute(start["x"], start["y"]))
                elif mode == "direct":
                    dx, dy = (sign * distance, 0.0) if axis == "pan" else (0.0, sign * distance)
                    go, come_back = (lambda: cam.relative(dx, dy)), (lambda: cam.relative(-dx, -dy))
                else:
                    move = ({"move_mode": "ContinuousMove", "speed": speed, "continuous_duration": seconds}
                            if mode == "continuous" else {"move_mode": "RelativeMove", "distance": distance, "speed": 1.0})
                    go = lambda move=move, word=word, axis=axis: self.turning._ptz(**move, **{axis: word})   # noqa: E731
                    come_back = lambda move=move, back=back, axis=axis: self.turning._ptz(**move, **{axis: back})   # noqa: E731
                there = await self._track(axis, go, wait)
                if there is None:
                    out[axis] = "no pictures"
                    continue
                if mode == "continuous":
                    there["deg_per_s_at_speed"] = round(there["degrees"] / seconds, 1)
                elif mode in ("relative", "direct"):
                    there["per_unit"] = round(there["degrees"] / (sign * distance), 1)
                if mode in ("direct", "absolute"):
                    there["position_after"] = await cam.status()
                if opts.get("back", True) is not False:
                    home = await self._track(axis, come_back, wait)
                    there["back_degrees"] = home["degrees"] if home else None
                out[axis] = there
                if mode == "absolute":
                    break   # (one move does both)
            if self.turning is not None:
                self.turning.pan = self.turning.tilt = None
            logger.info(f"👁️ measured the camera's turning: {json.dumps({k: v for k, v in out.items() if k != 'tune'})}")
            return out

    async def _track(self, axis: str, send: Callable[[], Awaitable], wait: float) -> dict | None:
        """Send one move and follow the picture for `wait` seconds: how far it turned (degrees
        right or up, by the picture), when it began and stopped moving, picture by picture."""
        fovs = {"pan": self.tune["h_fov"], "tilt": self.tune["v_fov"]}
        prev = await self.feed.next_after(time.monotonic())
        if prev is None:
            return None
        first, t0 = prev, time.monotonic()
        await send()
        moved = {"pan": 0.0, "tilt": 0.0}
        series, weakest = [], 99.0
        while time.monotonic() - t0 < wait:
            frame = await self.feed.next_after(prev.at)
            if frame is None:
                break
            dx, dy, peak = await asyncio.to_thread(shift, prev.jpeg, frame.jpeg, 320, True)
            moved["pan"] -= dx * fovs["pan"]
            moved["tilt"] += dy * fovs["tilt"]
            weakest = min(weakest, peak)
            series.append((round(frame.at - t0, 1), round(moved[axis], 1)))
            prev = frame
        moving = [t for (t, d), (_, d0) in zip(series, [(0.0, 0.0)] + series) if abs(d - d0) >= 0.4]
        direct = await asyncio.to_thread(shift, first.jpeg, prev.jpeg, 320, True)
        other = "tilt" if axis == "pan" else "pan"
        return {"degrees": round(moved[axis], 1), "other_degrees": round(moved[other], 1), "weakest_match": round(weakest, 1),
                "moving_from_s": moving[0] if moving else None, "still_from_s": moving[-1] if moving else None,
                "direct_check_deg": round((-direct[0] * fovs["pan"]) if axis == "pan" else direct[1] * fovs["tilt"], 1),
                "series": series[::2]}

    async def onvif_check(self) -> dict:
        """The camera's own ONVIF: can it be reached, and where does it say it points.
        Numbers only."""
        if self.cam is None:
            return {"ok": False, "why": "no stream address"}
        if not self.cam.ready:
            await self.cam.connect()
        out: dict = {"ok": self.cam.ready, **self.cam.describe()}
        if self.cam.ready:
            try:
                out["position"] = await self.cam.status()
            except onvif_ptz.OnvifError as e:
                out["ok"], out["position_problem"] = False, str(e)
        return out

    def status(self) -> dict:
        frame = self.feed.latest()
        turning = self.turning
        return {"configured": self.configured, "turning": turning is not None,
                "turning_by": None if turning is None else "camera" if turning.by_camera else "home assistant" if self.entity else None,
                "pan": None if turning is None or turning.pan is None else round(turning.pan, 1),
                "tilt": None if turning is None or turning.tilt is None else round(turning.tilt, 1),
                "open": self.feed.running, "watching": self.watching,
                "picture_age_s": round(time.monotonic() - frame.at, 1) if frame else None,
                "pictures_kept": len(self.feed.frames), "switch": self._switch_state,
                "person_sensor": self.person, "privacy_switch": self.privacy, "gap_min": self.gap_s / 60,
                "facing": self.facing(), "views": self.views, "walls": self.walls, "tune": dict(self.tune)}


EYES = Eyes()
