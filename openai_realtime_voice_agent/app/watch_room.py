"""Watching the TV through the room camera (her eyes, eyes.py), for watch together.

How it goes
- Once, on the camera page, Espen turns the camera to the TV and drags four dots onto the
  TV's corners. That saves where the camera faces (room_view, in eyes.py's degrees) and the
  corners in its picture there (room_corners), in watch.json (watch_mode.py).
- When watching starts on the TV with the room camera, the camera turns to that view and
  stays there: while the film is on her eyes don't turn or follow her looks, and her turns
  get the film's pictures instead of her eyes' glimpse (eyes.py, film()).
- Every CHECK_S the newest small picture from the camera's stream is cut down to the TV and
  checked, the way LolaPC checks the webcam: a scene cut (a big change since the last check)
  sends a picture, never closer than SOONEST_S; otherwise one every EVERY_S while it changes;
  nothing while it's black.
- A picture to send comes from the camera's full (4K) stream, cut out by the corners and
  straightened to 640x360, so the film is sharp even though the TV is a small part of the
  room. When the full stream doesn't answer, it's cut from the small picture instead.
- While the subtitles are read (subtitles.py, on unless switched off on the camera page), the
  full stream stays open for that, and the pictures are cut from it.

Nothing here is kept: each picture goes to watch_mode.py, which keeps the newest two.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import TYPE_CHECKING

from app import eyes as eyes_mod
from app.subtitles import SUBTITLES

try:
    from PIL import Image
    BILINEAR = getattr(Image, "Resampling", Image).BILINEAR   # (older Pillow: Image.BILINEAR)
    QUAD = getattr(Image, "Transform", Image).QUAD
except ImportError:   # (the add-on has it; without it there's no room camera)
    Image = BILINEAR = QUAD = None

if TYPE_CHECKING:
    from app.watch_mode import WatchMode

logger = logging.getLogger(__name__)

CHECK_S = 1.0         # the picture is checked this often
CUT = 35              # this big a change from one check to the next is a scene cut (0-255, as LolaPC)
CHANGED = 8           # this much since the last picture sent: the picture has changed
DARK = 20             # no brighter than this anywhere: black (the TV is off)
WIDTH = 640           # the pictures she gets (16:9: 640x360, about 300 tokens)
QUALITY = 85


def cut(jpeg: bytes, corners, width: int = WIDTH) -> "Image.Image":
    """The part of a picture inside four corners (0 to 1 across it: top left, top right,
    bottom right, bottom left), straightened to 16:9 and `width` wide. No corners: the whole
    picture, `width` wide."""
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    size = (width, round(width * 9 / 16))
    if not corners:
        return image.resize(size, BILINEAR)
    w, h = image.size
    (tlx, tly), (trx, try_), (brx, bry), (blx, bly) = [(float(x) * w, float(y) * h) for x, y in corners]
    # (Pillow wants them as top left, bottom left, bottom right, top right)
    return image.transform(size, QUAD, (tlx, tly, blx, bly, brx, bry, trx, try_), BILINEAR)


def cut_jpeg(jpeg: bytes, corners, width: int = WIDTH) -> bytes:
    out = io.BytesIO()
    cut(jpeg, corners, width).save(out, "JPEG", quality=QUALITY)
    return out.getvalue()


def check(jpeg: bytes, corners) -> tuple[list[int], bool]:
    """A small grey copy of the TV's part of the picture (for change()), and whether it's black."""
    grey = list(cut(jpeg, corners, 64).convert("L").resize((32, 18), BILINEAR).tobytes())
    return grey, max(grey) <= DARK


def change(a: list[int], b: list[int]) -> float:
    """How different two small grey pictures are (0 to 255 on average)."""
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


class RoomTV:
    """The room camera as the TV's picture while watching together."""

    def __init__(self, eyes: "eyes_mod.Eyes | None" = None) -> None:
        self._eyes = eyes
        self._task: asyncio.Task | None = None
        self.sent = 0
        self.sharp = 0        # ... of them from the full stream

    @property
    def eyes(self) -> "eyes_mod.Eyes":
        return self._eyes or eyes_mod.EYES

    @property
    def usable(self) -> bool:
        return Image is not None and self.eyes.configured

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, watch: "WatchMode") -> str:
        """Turn to the TV and start sending its pictures to watch. Returns a problem, or ""."""
        if not self.usable:
            return "The room camera isn't set up (lola_eyes_rtsp)."
        await self.stop()
        problem = await self.eyes.film(True, watch.settings.get("room_view"))
        if problem:
            return problem
        self.sent = self.sharp = 0
        self._task = asyncio.create_task(self._run(watch))
        self.subtitles(watch)
        return ""

    def subtitles(self, watch: "WatchMode") -> None:
        """Read the subtitles while watching, unless switched off (also when that changes)."""
        if self.running and watch.settings.get("subtitles", True):
            if not SUBTITLES.running:
                SUBTITLES.reset_counts()
                SUBTITLES.start(watch, self.eyes)
        elif SUBTITLES.running:
            asyncio.create_task(SUBTITLES.stop())

    async def stop(self) -> None:
        await SUBTITLES.stop()
        task, self._task = self._task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.eyes.watching:
            await self.eyes.film(False)

    async def _run(self, watch: "WatchMode") -> None:
        from app.watch_mode import EVERY_S, SOONEST_S
        last = sent = None             # small grey copies: the last check's, the last sent picture's
        sent_at, was_dark = 0.0, False
        while True:
            await asyncio.sleep(CHECK_S)
            frame = self.eyes.feed.latest()
            if frame is None:          # (no picture just now: watch_mode stops after a while)
                continue
            watch.heard()
            corners = watch.settings.get("room_corners")
            try:
                grey, dark = await asyncio.to_thread(check, frame.jpeg, corners)
            except Exception as e:     # (a broken picture: the next one)
                logger.warning(f"🎬 couldn't use the room camera's picture: {e!r}")
                continue
            since, why = time.monotonic() - sent_at, ""
            if not dark:
                if sent is None:
                    why = "first"
                elif last is not None and change(last, grey) >= CUT and since >= SOONEST_S:
                    why = "scene cut"
                elif since >= EVERY_S and change(sent, grey) >= CHANGED:
                    why = "changed"
            last = grey
            if dark != was_dark:
                was_dark = dark
                logger.info("🎬 the TV's picture is black (is it on?)" if dark else "🎬 the TV's picture is back")
                await watch.set_dark(dark)
            if not why:
                continue
            sent, sent_at = grey, time.monotonic()
            jpeg = await self._sharp(corners)
            if jpeg is None:
                jpeg = await asyncio.to_thread(cut_jpeg, frame.jpeg, corners)
            else:
                self.sharp += 1
            self.sent += 1
            await watch.room_picture(jpeg)

    async def _sharp(self, corners) -> bytes | None:
        """The TV from the camera's full stream, cut out and straightened."""
        jpeg = SUBTITLES.latest_tv()   # (the full stream is open already for the subtitles)
        if jpeg is not None:
            return jpeg
        full = await eyes_mod.full_picture(self.eyes.full_url)
        if full is None:
            return None
        try:
            return await asyncio.to_thread(cut_jpeg, full, corners)
        except Exception as e:
            logger.warning(f"🎬 couldn't cut the TV out of the full picture: {e!r}")
            return None

    # ----- for the camera page (Espen only: she doesn't get these) -----

    async def cut_for_page(self, corners) -> tuple[bytes | None, str]:
        """What she'd get with these corners, from the camera's picture now."""
        full, problem = await self.eyes.still(width=None)
        if full is None:
            return None, problem
        return await asyncio.to_thread(cut_jpeg, full, corners), ""


ROOM_TV = RoomTV()
