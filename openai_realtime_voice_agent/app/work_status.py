"""Lola Work and voice Lola: two bodies, one mind.

Lola Work (work mode on Espen's PC, Documents\\HomeLab\\LolaPC\\work) does long jobs with
her own session; voice Lola stays in the loop through this module:

  POST /work/status  Lola Work posts what she's doing, in her own words: the job, its
                     state, her latest notes, an open question. text() turns it into a
                     block that goes into every new voice conversation (ha_agent.py), and
                     mid-conversation when it changes.
  GET  /work/inbox   Lola Work waits here (long poll) for things Espen said to voice
                     Lola for her work self. While it's polling, a job is open.
  POST /work/show    a picture from Lola Work (a preview of her avatar, say) for the
                     room's screen: saved as the first look file, which avatar.py shows.

script.tell_my_work in Home Assistant fires `lola_work_message` {message}: on_message_event
queues it for the open job and fires `lola_work_message_ack` {ok, reason} back.

Words are never logged. The status survives restarts in work_status.json on the media share.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta

import aiohttp
from aiohttp import web

from app import memory

logger = logging.getLogger(__name__)

STATUS_FILE = memory.MEMORY_DIR / "work_status.json"
UPDATES_SHOWN = 5          # her latest notes in the block
UPDATE_CHARS = 400
KEEP_CLOSED = timedelta(hours=12)   # a closed job stays in her mind this long (her diary has the rest)
WAIT_S = 25                # how long an inbox poll is held open
GONE_S = WAIT_S + 15       # the work window counts as closed this long after its last poll
ACK_EVENT = "lola_work_message_ack"
MAX_PICTURE_BYTES = 15 * 1024 * 1024
TOOL_NAME = "tell_my_work"


class WorkStatus:
    def __init__(self) -> None:
        self.data = self._load()
        self._inbox: asyncio.Queue | None = None
        self._seen_at = 0.0       # the work window's last poll
        self.shown_at = 0.0       # when a work picture last went to the room screen

    @property
    def window_open(self) -> bool:
        return time.monotonic() - self._seen_at < GONE_S

    def text(self) -> str:
        """The block for her conversations ("" when there's no job to mention)."""
        d = self.data
        if not d.get("task"):
            return ""
        updated = _parse(d.get("updated"))
        now = memory.now()
        if d.get("closed"):
            if not updated or now - updated > KEEP_CLOSED:
                return ""
            return (f"# Your work on Espen's PC\nYou (in work mode on his PC, Lola Work) worked on: {d['task']}. "
                    f"That job is closed now ({memory.ago(updated, now)}).\n" + self._updates())
        state = d.get("state") or "working"
        if not self.window_open:
            state = "paused (the work window on his PC is closed)"
        lines = [
            "# Your work on Espen's PC",
            f"This is you, in work mode on his PC (Lola Work), working on: {d['task']}.",
            f"Right now: {state}" + (f" (updated {memory.ago(updated, now)})." if updated else "."),
            self._updates(),
        ]
        if d.get("question"):
            lines.append(f"Waiting on Espen: {d['question']}")
        if self.window_open:
            lines.append(f"To pass something Espen says on to yourself there, use the {TOOL_NAME} tool.")
        return "\n".join(filter(None, lines))

    def signature(self) -> str:
        """Changes only when what she'd be told changes (not with the minutes-ago in text())."""
        d = self.data
        text = self.text()
        if not text:
            return ""
        updates = d.get("updates") or []
        return json.dumps([d.get("job"), d.get("state"), d.get("question"), d.get("closed"), len(updates),
                           updates[-1].get("text") if updates else "", self.window_open])

    def _updates(self) -> str:
        updates = self.data.get("updates") or []
        if not updates:
            return ""
        return "What you've noted there lately (your own words):\n" + "\n".join(
            f"- ({_clock(u.get('at'))}) {u.get('text', '')}" for u in updates[-UPDATES_SHOWN:])

    # ---------- Lola Work's side ----------

    async def handle_status(self, request: web.Request) -> web.Response:
        """POST /work/status {job, task, state?, update?, question?, closed?}"""
        sent = await _json(request)
        job = str(sent.get("job") or "")
        if not job:
            raise web.HTTPBadRequest(text="job missing")
        d = self.data if self.data.get("job") == job else {"job": job, "updates": []}
        for key in ("task", "state"):
            if isinstance(sent.get(key), str) and sent[key].strip():
                d[key] = sent[key].strip()[:200]
        if "question" in sent:
            d["question"] = str(sent["question"]).strip()[:UPDATE_CHARS] or None
        if isinstance(sent.get("update"), str) and sent["update"].strip():
            d["updates"] = (d.get("updates") or []) + [{"at": memory.now().isoformat(timespec="minutes"),
                                                       "text": " ".join(sent["update"].split())[:UPDATE_CHARS]}]
            d["updates"] = d["updates"][-UPDATES_SHOWN * 2:]
        d["closed"] = bool(sent.get("closed"))
        d["updated"] = memory.now().isoformat(timespec="minutes")
        self.data = d
        self._save()
        self._seen_at = time.monotonic()
        logger.info(f"🛠️ Lola Work status: {d.get('state', '')}" + (" (closed)" if d["closed"] else ""))
        return web.json_response({"ok": True})

    async def handle_inbox(self, request: web.Request) -> web.Response:
        """GET /work/inbox: waits up to WAIT_S for messages Espen said by voice."""
        if not self.window_open:
            logger.info("🛠️ Lola Work window is open")
        self._seen_at = time.monotonic()
        queue = self._queue()
        messages = []
        try:
            messages.append(await asyncio.wait_for(queue.get(), WAIT_S))
            while not queue.empty():
                messages.append(queue.get_nowait())
        except asyncio.TimeoutError:
            pass
        self._seen_at = time.monotonic()
        return web.json_response({"messages": messages})

    async def handle_show(self, request: web.Request) -> web.Response:
        """POST /work/show (an image as the body): onto the room's screen."""
        body = await request.read()
        if not body or len(body) > MAX_PICTURE_BYTES or not (body[:8] == b"\x89PNG\r\n\x1a\n" or body[:3] == b"\xff\xd8\xff"):
            raise web.HTTPBadRequest(text="expected a PNG or JPEG under 15 MB")
        from app.avatar import LOOK_FILES   # (here, so avatar.py can import this module)
        await asyncio.to_thread(_write_atomic, LOOK_FILES[0], body)
        self.shown_at = time.monotonic()
        logger.info("🛠️ a picture from Lola Work is on the room screen")
        return web.json_response({"ok": True})

    # ---------- voice Lola's side ----------

    async def on_message_event(self, data: dict, token: str) -> None:
        """script.tell_my_work fired `lola_work_message`: pass it on if a job is open."""
        started = time.monotonic()
        message = " ".join(str(data.get("message") or "").split())[:2000]
        if not message:
            result = {"ok": False, "reason": "There was nothing to pass on."}
        elif not self.window_open or self.data.get("closed") or not self.data.get("task"):
            result = {"ok": False, "reason": "No job is open in Lola Work on his PC right now, so it can't reach "
                                             "your work self. He can open one there."}
        else:
            self._queue().put_nowait({"text": message, "at": memory.now().isoformat(timespec="seconds")})
            result = {"ok": True, "reason": "Passed on to your work self; she'll pick it up as soon as she's free."}
            logger.info("🛠️ passed a voice message to Lola Work")
        # The script waits for the answer once it has fired the event: an instant answer could come first.
        await asyncio.sleep(max(0.0, 0.3 - (time.monotonic() - started)))
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(f"http://supervisor/core/api/events/{ACK_EVENT}", json=result,
                                        headers={"Authorization": f"Bearer {token}"},
                                        timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status >= 300:
                        logger.warning(f"🛠️ couldn't fire {ACK_EVENT}: HTTP {response.status}")
        except Exception as e:
            logger.warning(f"🛠️ couldn't fire {ACK_EVENT}: {e!r}")

    # ---------- storage ----------

    def _queue(self) -> asyncio.Queue:
        if self._inbox is None:
            self._inbox = asyncio.Queue()
        return self._inbox

    def _load(self) -> dict:
        try:
            data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        try:
            _write_atomic(STATUS_FILE, json.dumps(self.data, indent=1, ensure_ascii=False).encode("utf-8"))
        except OSError as e:
            logger.warning(f"🛠️ couldn't save the work status: {e!r}")


def _write_atomic(path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    part.write_bytes(data)
    os.replace(part, path)


def _parse(stamp) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp).astimezone(memory.now().tzinfo)
    except (TypeError, ValueError):
        return None


def _clock(stamp) -> str:
    moment = _parse(stamp)
    return f"{moment:%H:%M}" if moment else "?"


async def _json(request: web.Request) -> dict:
    try:
        sent = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="not JSON")
    if not isinstance(sent, dict):
        raise web.HTTPBadRequest(text="expected an object")
    return sent


WORK = WorkStatus()
