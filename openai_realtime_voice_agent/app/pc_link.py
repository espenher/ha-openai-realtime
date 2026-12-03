"""Espen's PC, and Lola looking at its screen.

His PC runs LolaPC (Documents\\HomeLab\\LolaPC\\lola_pc.py). It keeps the last ~40 s of
his screen in its own memory and asks here for work: GET /pc/wait waits up to WAIT_S for
a job (so the PC connects out, and nothing is opened on it), POST /pc/reply brings what
it saw. No picture leaves his PC until she looks.

She looks with script.look_at_screen in Home Assistant:
  1. the script fires `lola_look` (data: what, one of WHAT);
  2. the add-on asks the PC for the frames and saves them as the look files the room's
     screen shows (/media/look_N.jpg, as her camera does);
  3. the add-on fires `lola_look_ready` (ok, what, frames, app, title, or ok false and
     a reason she can say), which the script waits for;
  4. the script has ai_task describe the frames, and she gets that text.

WHAT:
  screen         his whole screen now
  just_happened  three frames from the seconds before he began to speak (note_he_spoke):
                 "did you see that?" comes after it happened, and the script runs a few
                 seconds after that
  pointer        a sharp close-up round his mouse pointer, plus the whole screen
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import logging
import os
import pathlib
import time

import aiohttp
from aiohttp import web

logger = logging.getLogger(__name__)

WHAT = ("screen", "just_happened", "pointer")
WAIT_S = 25            # how long a /pc/wait is held open
GONE_S = WAIT_S + 10   # the PC counts as gone this long after its last wait
REPLY_S = 5.0          # how long a look waits for the PC
SPOKE_S = 30.0         # his last words count as "when he asked" this long
LOOK_FILES = tuple(pathlib.Path(f"/media/look_{n}.jpg") for n in (1, 2, 3))   # avatar.py shows these
READY_EVENT = "lola_look_ready"


class PCLink:
    def __init__(self) -> None:
        self._jobs: asyncio.Queue = asyncio.Queue()
        self._replies: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._seen_at = 0.0       # the PC's last wait
        self._spoke_at = 0.0      # when he last began to speak to her
        self.looked_at = 0.0      # when she last looked at his screen
        self.files = LOOK_FILES

    @property
    def connected(self) -> bool:
        return time.monotonic() - self._seen_at < GONE_S

    def note_he_spoke(self, at: float) -> None:
        """He began to speak to her (time.monotonic()): a wake, or a turn in active mode."""
        self._spoke_at = at

    # ---------- the PC app's side ----------

    async def handle_wait(self, request: web.Request) -> web.Response:
        """GET /pc/wait: the PC waits here for a job."""
        if not self.connected:
            logger.info("🖥️ his PC is connected (LolaPC)")
        self._seen_at = time.monotonic()
        if request.query.get("hello"):   # (just starting: answered at once, so it knows it's connected)
            return web.Response(status=204)
        until = self._seen_at + WAIT_S
        while True:
            try:
                job = await asyncio.wait_for(self._jobs.get(), max(0.0, until - time.monotonic()))
            except asyncio.TimeoutError:
                self._seen_at = time.monotonic()
                return web.Response(status=204)
            if job["_until"] > time.monotonic():   # (not one that's been given up on)
                self._seen_at = time.monotonic()
                return web.json_response({k: v for k, v in job.items() if not k.startswith("_")})

    async def handle_reply(self, request: web.Request) -> web.Response:
        """POST /pc/reply: what the PC saw, for the job with that id."""
        data = await request.json()
        future = self._replies.pop(data.get("id"), None)
        if future is not None and not future.done():
            future.set_result(data)
        return web.Response(status=204)

    # ---------- her side ----------

    async def look(self, what: str) -> dict:
        """Ask the PC for frames and save them as the look files. Returns what the script is told."""
        result, _ = await self.look_with_frames(what)
        return result

    async def look_with_frames(self, what: str) -> tuple[dict, list[bytes]]:
        """look(), plus the JPEG frames themselves (her direct brain sees them, claude_brain.py)."""
        if what not in WHAT:
            what = "screen"
        if not self.connected:
            return {"ok": False, "what": what, "reason": "His PC app (LolaPC) isn't running, so you can't see his screen."}, []
        now = time.monotonic()
        ago = now - self._spoke_at if now - self._spoke_at < SPOKE_S else 0.0
        reply = await self.ask({"what": what, "ago": round(ago, 2)})
        if reply is None:
            return {"ok": False, "what": what, "reason": "His PC didn't answer in time."}, []
        if reply.get("error"):
            logger.info(f"🖥️ she couldn't look at his screen: {reply['error']}")
            return {"ok": False, "what": what, "reason": str(reply["error"])}, []
        try:
            frames = [base64.b64decode(f) for f in reply.get("frames") or []][:len(self.files)]
        except (ValueError, TypeError):
            frames = []
        if not frames:
            return {"ok": False, "what": what, "reason": "No pictures came from his PC."}, []
        await asyncio.to_thread(save_look_files, frames)
        self.looked_at = time.monotonic()
        logger.info(f"🖥️ she looks at his screen: {what} ({len(frames)} frame(s)"
                    + (f", from {ago:.1f}s back" if what == "just_happened" else "") + ")")
        return {"ok": True, "what": what, "frames": len(frames),
                "app": str(reply.get("app") or ""), "title": str(reply.get("title") or "")}, frames

    async def ask(self, job: dict, timeout: float = REPLY_S) -> dict | None:
        """Give the PC a job ("what", and whatever else that needs) and wait for its reply.
        None if it didn't answer in time. (Her cameras use this for a webcam on his PC.)"""
        job_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._replies[job_id] = future
        self._jobs.put_nowait({**job, "id": job_id, "_until": time.monotonic() + timeout})
        try:
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            self._replies.pop(job_id, None)
            return None

    async def on_look_event(self, data: dict, token: str) -> None:
        """script.look_at_screen fired `lola_look`: look, and tell it how that went."""
        started = time.monotonic()
        try:
            result = await self.look(str(data.get("what") or "screen"))
        except Exception as e:
            logger.warning(f"🖥️ looking at his screen failed: {e!r}")
            result = {"ok": False, "what": str(data.get("what") or ""), "reason": "Looking at his screen failed."}
        # The script waits for the answer once it has fired the event: an instant answer
        # (no PC) could come before it waits.
        await asyncio.sleep(max(0.0, 0.3 - (time.monotonic() - started)))
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(f"http://supervisor/core/api/events/{READY_EVENT}", json=result,
                                        headers={"Authorization": f"Bearer {token}"},
                                        timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status >= 300:
                        logger.warning(f"🖥️ couldn't fire {READY_EVENT}: HTTP {response.status}")
        except Exception as e:
            logger.warning(f"🖥️ couldn't fire {READY_EVENT}: {e!r}")


def save_look_files(frames: list[bytes]) -> None:
    """Save what she looks at as the look files her room's screen shows (avatar.py)."""
    for path, jpeg in zip(LOOK_FILES, frames):
        part = path.with_suffix(".part")
        part.write_bytes(jpeg)
        os.replace(part, path)   # (whole, so nobody reads half a picture)


PC_LINK = PCLink()
