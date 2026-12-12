"""Reading the film's subtitles off the TV, for watch together (watch_mode.py).

How it goes
- While they watch the TV through the room camera (watch_room.py), the camera's full (4K)
  stream stays open as well, cut down by ffmpeg to the part of its picture around the TV,
  READ_FPS pictures a second. (The small stream, which the film's pictures are checked on,
  is far too small to read from: the TV is a small part of the room.)
- Each picture is straightened by the TV's corners (TV_WIDTH wide: about twice the size the
  TV has in a 4K picture, which helps the reader), and its bottom part (BAND, where subtitles
  go) becomes a small black-and-white copy of its letters: what's bright and right next to a
  sharp edge (subtitles are white letters with a dark edge), MASK wide.
- When those letters have changed since the last line read (most of them in other places),
  and are the same as in the picture before (so a line isn't caught as it changes), the band
  goes to the watcher's cheap model, which writes out the subtitle, or nothing. At most one
  read every SOONEST_S, one at a time.
- A line it read goes to watch_mode.py (heard_line), which drops one it already has.
- The film's pictures for the watcher are cut from this stream too (latest_tv), instead of
  opening the full stream for each one.

Only with the room camera: with LolaPC (a webcam or his screen) nothing is read yet. It can
be switched off on the camera page (watch.json "subtitles"). Nothing is kept here, and no
subtitle goes in the log: only counts.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import time
from typing import TYPE_CHECKING

from app import eyes as eyes_mod

try:
    import numpy as np
    from PIL import Image
    BILINEAR = getattr(Image, "Resampling", Image).BILINEAR
    BICUBIC = getattr(Image, "Resampling", Image).BICUBIC
    QUAD = getattr(Image, "Transform", Image).QUAD
except ImportError:   # (the add-on has them; without them there's no room camera)
    np = Image = BILINEAR = BICUBIC = QUAD = None

if TYPE_CHECKING:
    from app.watch_mode import WatchMode

logger = logging.getLogger(__name__)

READ_FPS = 2           # pictures a second from the full stream while reading
MARGIN = 0.02          # kept around the TV's corners when ffmpeg cuts the camera's picture down
TV_WIDTH = 1400        # the TV straightened this wide (16:9)
FILM_WIDTH = 640       # the film's pictures for the watcher (as watch_room.py's)
BAND = (0.64, 0.98)    # the subtitle band: from and to, 0 to 1 down the TV
MASK = 350            # the letters' copy is this wide (a quarter of TV_WIDTH)
EDGE = 60              # this big a step in brightness between neighbours is a sharp edge (0-255)
BRIGHT = 170           # letters are at least this bright, and next to a sharp edge
MIN_TEXT = 40          # fewer letter pixels than this: no subtitle
CHANGED = 0.5          # this different from the last line read (0 the same, 1 nothing in common): a new line
STEADY = 0.3           # ...and no more than this different from the picture before (not mid-change)
SOONEST_S = 1.0        # reads at most this often
FRESH_S = 3.0          # a picture older than this isn't "now" (latest_tv)
QUALITY = 90

READER_PROMPT = (
    "You read subtitles off a TV. Each picture is the bottom part of a TV screen, photographed from "
    "across a room and straightened. Reply with JSON only: text is the subtitle exactly as written, "
    "its lines joined with a space (keep a speaker's name or a leading dash if it has one). text is "
    "empty when there's no subtitle, or it's too blurry to read. Leave out a word you can't make out "
    "rather than guess it. Channel logos, menus, a progress bar or a clock aren't subtitles.")
READER_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


# ---------- pictures ----------

def crop_box(corners) -> tuple[float, float, float, float]:
    """(x, y, width, height), 0 to 1 across the camera's picture: the TV, with a margin."""
    xs, ys = [c[0] for c in corners], [c[1] for c in corners]
    x0, y0 = max(0.0, min(xs) - MARGIN), max(0.0, min(ys) - MARGIN)
    x1, y1 = min(1.0, max(xs) + MARGIN), min(1.0, max(ys) + MARGIN)
    return x0, y0, max(0.01, x1 - x0), max(0.01, y1 - y0)


def crop_filter(box) -> str:
    """ffmpeg's -vf: READ_FPS pictures a second, cut down to the box (even sizes, for JPEG)."""
    x, y, w, h = box
    return (f"fps={READ_FPS},crop=floor(iw*{w:.4f}/2)*2:floor(ih*{h:.4f}/2)*2:"
            f"floor(iw*{x:.4f}):floor(ih*{y:.4f})")


def in_box(corners, box) -> list[list[float]]:
    """The TV's corners as they are in the cut-down picture."""
    x, y, w, h = box
    return [[(cx - x) / w, (cy - y) / h] for cx, cy in corners]


def straighten(jpeg: bytes, corners, width: int) -> "Image.Image":
    """The TV out of a picture, straightened to 16:9 and `width` wide."""
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = image.size
    (tlx, tly), (trx, try_), (brx, bry), (blx, bly) = [(cx * w, cy * h) for cx, cy in corners]
    size = (width, round(width * 9 / 16))
    return image.transform(size, QUAD, (tlx, tly, blx, bly, brx, bry, trx, try_), BICUBIC)


def band_of(tv: "Image.Image") -> "Image.Image":
    w, h = tv.size
    return tv.crop((0, round(h * BAND[0]), w, round(h * BAND[1])))


def text_map(band: "Image.Image"):
    """The band's letters: True where it's bright and right next to a sharp edge."""
    w, h = band.size
    grey = np.asarray(band.convert("L").resize((MASK, max(8, round(MASK * h / w))), BILINEAR), np.int16)
    step = np.zeros(grey.shape, bool)
    step[:, 1:] = np.abs(np.diff(grey, axis=1)) >= EDGE
    step[1:, :] |= np.abs(np.diff(grey, axis=0)) >= EDGE
    near = step.copy()   # (a step next door counts too: the edge is between two pixels)
    near[:, :-1] |= step[:, 1:]
    near[:-1, :] |= step[1:, :]
    return near & (grey >= BRIGHT)


def _grow(mask):
    """The letters a pixel bigger each way (so a pixel's jitter between pictures doesn't count)."""
    grown = mask.copy()
    grown[:, 1:] |= mask[:, :-1]
    grown[:, :-1] |= mask[:, 1:]
    grown[1:, :] |= mask[:-1, :]
    grown[:-1, :] |= mask[1:, :]
    return grown


def difference(a, b) -> float:
    """How different two bands' letters are: 0 the same, 1 nothing in common. A letter pixel
    counts as shared when the other has one there or right next to it."""
    total = np.count_nonzero(a) + np.count_nonzero(b)
    if not total:
        return 0.0
    return 1 - (np.count_nonzero(a & _grow(b)) + np.count_nonzero(b & _grow(a))) / total


def _jpeg(image: "Image.Image") -> bytes:
    out = io.BytesIO()
    image.save(out, "JPEG", quality=QUALITY)
    return out.getvalue()


def look(jpeg: bytes, corners) -> tuple[bytes, object]:
    """One picture from the stream: (the subtitle band as a JPEG, its text map)."""
    band = band_of(straighten(jpeg, corners, TV_WIDTH))
    return _jpeg(band), text_map(band)


# ---------- reading ----------

class Subtitles:
    """Reads the subtitles off the TV while watching together with the room camera."""

    def __init__(self) -> None:
        self.feed: eyes_mod.Feed | None = None
        self._task: asyncio.Task | None = None
        self._reading: asyncio.Task | None = None
        self._box: tuple | None = None
        self._watch: "WatchMode | None" = None
        self._structured = True
        self.reset_counts()

    def reset_counts(self) -> None:
        self.counts = {"pictures": 0, "reads": 0, "lines": 0, "empty": 0, "failed": 0, "input": 0, "output": 0}

    @property
    def usable(self) -> bool:
        return np is not None and Image is not None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, watch: "WatchMode", eyes: "eyes_mod.Eyes") -> None:
        """Start reading (watch_room.py, when watching starts with the room camera)."""
        corners = watch.settings.get("room_corners")
        if not self.usable or not corners or self.running:
            return
        self._watch = watch
        self._box = crop_box(corners)
        self.feed = eyes_mod.Feed(eyes.full_url, filters=crop_filter(self._box), quality=3,
                                  name="the camera's full stream (subtitles)")
        self.feed.start()
        self._task = asyncio.create_task(self._run(watch))
        logger.info("🎬 reading the subtitles off the TV")

    async def stop(self) -> None:
        task, self._task = self._task, None
        reading, self._reading = self._reading, None
        for t in (task, reading):
            if t is not None and t is not asyncio.current_task():
                t.cancel()
        if self.feed is not None:
            await self.feed.stop()
            self.feed = None
        if task is not None:
            c = self.counts
            logger.info(f"🎬 subtitles: {c['pictures']} pictures, {c['reads']} read ({c['lines']} new line(s), "
                        f"{c['empty']} with none, {c['failed']} failed; input {c['input']}, output {c['output']} tokens)")

    def latest_tv(self, width: int = FILM_WIDTH) -> bytes | None:
        """The TV now, straightened, from this sharp stream (None: not reading, or no picture now)."""
        frame = self.feed.latest(FRESH_S) if self.feed is not None and self.feed.running else None
        corners = self._watch.settings.get("room_corners") if self._watch is not None else None
        if frame is None or not corners or self._box is None:
            return None
        try:
            return _jpeg(straighten(frame.jpeg, in_box(corners, self._box), width))
        except Exception:
            return None

    async def _run(self, watch: "WatchMode") -> None:
        last_at, last_read, before, read_at = 0.0, None, None, 0.0
        while True:
            frame = await self.feed.next_after(last_at, timeout=30)
            if frame is None:
                continue   # (no picture for a while: the feed tries again by itself)
            last_at = frame.at
            corners = watch.settings.get("room_corners")
            if not corners:
                continue
            if crop_box(corners) != self._box:   # the corners were moved on the camera page: cut anew
                logger.info("🎬 the TV's corners changed: reading the subtitles from the new place")
                await self.feed.stop()
                self._box = crop_box(corners)
                self.feed = eyes_mod.Feed(self.feed.url, filters=crop_filter(self._box), quality=3,
                                          name="the camera's full stream (subtitles)")
                self.feed.start()
                last_at, last_read, before = 0.0, None, None
                continue
            try:
                band, found = await asyncio.to_thread(look, frame.jpeg, in_box(corners, self._box))
            except Exception as e:
                logger.warning(f"🎬 couldn't use the full stream's picture: {e!r}")
                continue
            self.counts["pictures"] += 1
            if self.counts["pictures"] == 1:
                self._say_size(frame.jpeg, corners)
            previous, before = before, found
            if np.count_nonzero(found) < MIN_TEXT:   # no subtitle now
                last_read = found
                continue
            if previous is None or difference(found, previous) > STEADY:
                continue                         # still changing: the next picture
            if last_read is not None and difference(found, last_read) < CHANGED:
                continue                         # the line already read
            if time.monotonic() - read_at < SOONEST_S or (self._reading is not None and not self._reading.done()):
                continue                         # (caught again in the next picture)
            last_read, read_at = found, time.monotonic()
            self._reading = asyncio.create_task(self._read(watch, frame.at - watch.started, band))

    def _say_size(self, jpeg: bytes, corners) -> None:
        """Once: how big the TV is in the camera's full picture (numbers only; small means hard to read)."""
        try:
            w, h = Image.open(io.BytesIO(jpeg)).size
        except Exception:
            return
        xs, ys = [c[0] for c in corners], [c[1] for c in corners]
        box = self._box
        tv_w = round(w * (max(xs) - min(xs)) / box[2])
        tv_h = round(h * (max(ys) - min(ys)) / box[3])
        logger.info(f"🎬 the TV is about {tv_w}x{tv_h} pixels in the camera's full picture "
                    f"(cut down to {w}x{h})")

    async def _read(self, watch: "WatchMode", at_s: float, band: bytes) -> None:
        request = {
            "model": watch.reader_model(), "max_tokens": 200, "system": READER_PROMPT,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(band).decode("ascii")}},
                {"type": "text", "text": "The subtitle, if there is one."},
            ]}],
        }
        if self._structured:
            request["output_config"] = {"format": {"type": "json_schema", "schema": READER_SCHEMA}}
        try:
            try:
                message = await watch._anthropic().messages.create(**request)
            except Exception as e:
                if not self._structured or getattr(e, "status_code", None) != 400:
                    raise
                self._structured = False   # (a model without checked JSON: just asked for it)
                request.pop("output_config")
                message = await watch._anthropic().messages.create(**request)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.counts["failed"] += 1
            if self.counts["failed"] in (1, 10, 100):
                logger.warning(f"🎬 reading a subtitle failed ({self.counts['failed']} so far): {e!r}")
            return
        self.counts["reads"] += 1
        self.counts["input"] += message.usage.input_tokens or 0
        self.counts["output"] += message.usage.output_tokens or 0
        text = "".join(b.text for b in message.content if b.type == "text")
        try:
            line = str(json.loads(text[text.index("{"):text.rindex("}") + 1]).get("text") or "")
        except ValueError:
            line = ""
        line = " ".join(line.split())[:300]
        if not line:
            self.counts["empty"] += 1
            return
        if watch.heard_line(at_s, line):
            self.counts["lines"] += 1


SUBTITLES = Subtitles()
