"""Writing with Lola: the chat page (static/chat_page.html).

The page is a tab of the add-on's panel in Home Assistant, next to the camera page
(cameras.py serves both, on the ingress port only), so it works wherever he can log in to
Home Assistant. What he writes goes to the same brain as what he says, in the same
conversation, with the same memories, diary and chat log (kind "typed"; claude_brain.py).
Her answer goes to the page while she writes it, and is never spoken.

How a message goes
- The page sends it (POST /chat/send) with an id of its own, so sending it again after a lost
  connection can't make two of it. Photos come with it and are shown to her in the same turn.
- She answers one turn at a time. What he sends while she's writing waits, and all of it
  together is her next turn.
- If she can't answer, his messages say so, and he can have her try again (POST /chat/retry).
- Every open page hears everything (GET /chat/ws), so his PC and his phone show the same chat.

What she's told: that he's writing and reads her answers on this page, and that he's away
from home while he has that switched on here (only he sets it; nothing works it out).

Kept in CHAT_DIR: chat.json (the last MESSAGES_KEPT messages and the away switch) and photos/.
The log gets counts only, never words.

main.py → cameras.py starts the page; websocket_handler.py connects her (connect()).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
import secrets
import time
from typing import Awaitable, Callable

from aiohttp import web

from app import memory

logger = logging.getLogger(__name__)

PAGE = pathlib.Path(__file__).parent / "static" / "chat_page.html"
CHAT_DIR = pathlib.Path(os.environ.get("CHAT_DIR", "/data/chat"))
MESSAGES_KEPT = 1000     # older ones leave the page (her chat log and memory keep what matters)
MESSAGES_SENT = 60       # how many the page gets at a time
TEXT_CHARS = 8000        # one message at most
PHOTOS_PER_MESSAGE = 5
PHOTOS_PER_TURN = 8      # more waiting than this go in her next turn
ANSWER_S = 300           # an answer (with her tools, or after a turn she's in) later than this has failed

# What she's told (only facts: what to make of them is up to her).
WRITING = ("Not said by the user: Espen is writing to you on the chat page in Home Assistant, and reads what you "
           "write back there. None of it is spoken aloud. The page shows plain text.")
AWAY = " He's away from home."

ID = re.compile(r"^[A-Za-z0-9-]{8,40}$")
PHOTO = re.compile(r"^[A-Za-z0-9-]{8,60}\.jpg$")


class Chat:
    def __init__(self) -> None:
        self._messages: list[dict] = []   # {"id", "at", "from": "him"/"her", "text", "photos", ...}
        self._away = False
        self._pages: set[web.WebSocketResponse] = set()
        self._writing: str | None = None   # her answer so far, while she's writing one
        self._worker: asyncio.Task | None = None
        self._shrink: Callable[[bytes], bytes] = lambda data: data
        # Set by connect(): asks her (see websocket_handler.py), and a fresh ReplyTags per answer.
        self._ask: Callable[..., Awaitable[str]] | None = None
        self._tags: Callable[[], object] | None = None

    def connect(self, ask, tags) -> None:
        """ask(text, where=, aside=, photos=, on_text=, eyes=) → all she wrote. tags() → a
        ReplyTags (avatar.py) for one answer."""
        self._ask, self._tags = ask, tags

    # ---------- the page's server (cameras.py) ----------

    def add_routes(self, app: web.Application, shrink: Callable[[bytes], bytes]) -> None:
        """shrink: makes a picture a JPEG she can take (raises ValueError if it can't be read)."""
        self._shrink = shrink
        self._load()
        app.router.add_get("/chat", self._page)
        app.router.add_get("/chat/ws", self._ws)
        app.router.add_get("/chat/earlier", self._earlier_route)
        app.router.add_get("/chat/photo/{name}", self._photo_route)
        app.router.add_post("/chat/send", self._send_route)
        app.router.add_post("/chat/retry", self._retry_route)
        app.router.add_post("/chat/away", self._away_route)

    async def _page(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        """Page ← {"type": "all", ...} first, then "message" (new or changed), "writing" (she
        began, or stopped), "piece" (more of her answer) and "away"."""
        ws = web.WebSocketResponse(heartbeat=25, compress=False)   # (small messages, sent in order)
        await ws.prepare(request)
        newest = self._messages[-MESSAGES_SENT:]
        self._pages.add(ws)   # before the first message goes, so nothing of an answer going on is missed
        try:
            await ws.send_json({"type": "all", "messages": newest, "more": len(self._messages) > len(newest),
                                "away": self._away, "writing": self._writing})
            async for _ in ws:
                pass
        finally:
            self._pages.discard(ws)
        return ws

    async def _earlier_route(self, request: web.Request) -> web.Response:
        """GET /chat/earlier?before=<id>: the messages before that one."""
        at = self._index(request.query.get("before"))
        if at is None:
            return web.json_response({"messages": [], "more": False})
        start = max(0, at - MESSAGES_SENT)
        return web.json_response({"messages": self._messages[start:at], "more": start > 0},
                                 headers={"Cache-Control": "no-store"})

    async def _photo_route(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        path = CHAT_DIR / "photos" / name
        if not PHOTO.match(name) or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "private, max-age=604800, immutable"})

    async def _send_route(self, request: web.Request) -> web.Response:
        """POST /chat/send (form: id, text, photo, photo, ...)."""
        form = await request.post()
        key, text = str(form.get("id") or ""), str(form.get("text") or "").strip()
        files = [f for f in form.getall("photo", []) if hasattr(f, "file")]
        if not ID.match(key):
            return _no("That message couldn't be read.")
        if self._index(key) is not None:   # (sent again: the first one did arrive)
            return web.json_response({"ok": True})
        if not text and not files:
            return _no("There's nothing in that message.")
        if len(text) > TEXT_CHARS:
            return _no(f"That's too long: {TEXT_CHARS} characters at most.")
        if len(files) > PHOTOS_PER_MESSAGE:
            return _no(f"{PHOTOS_PER_MESSAGE} photos at most in one message.")
        if self._ask is None:
            return _no("Lola isn't set up to answer here (no second persona with an agent).")
        try:
            jpegs = [await asyncio.to_thread(self._shrink, f.file.read()) for f in files]
        except ValueError as e:
            return _no(str(e))
        if self._index(key) is not None:   # (the same message came twice at once)
            return web.json_response({"ok": True})
        names = [f"{key}-{n}.jpg" for n in range(1, len(jpegs) + 1)]
        message = {"id": key, "at": _now(), "from": "him", "text": text, "photos": names, "state": "waiting"}
        self._messages.append(message)
        try:
            await asyncio.to_thread(_write_photos, dict(zip(names, jpegs)))
        except OSError as e:
            self._messages.remove(message)
            logger.warning(f"💬 couldn't keep his photos: {e!r}")
            return _no("The photos couldn't be saved.")
        logger.info(f"💬 he wrote to her ({len(text)} characters" + (f", {len(names)} photo(s))" if names else ")"))
        self._save()
        await self._tell({"type": "message", "message": message})
        self._work()
        return web.json_response({"ok": True})

    async def _retry_route(self, request: web.Request) -> web.Response:
        """POST /chat/retry {id}: she tries again to answer this message, and the failed ones
        right next to it (they were one turn)."""
        at = self._index((await request.json()).get("id"))
        if at is None or not _failed(self._messages[at]):
            return _no("That message is answered already.")
        first = last = at
        while first > 0 and _failed(self._messages[first - 1]):
            first -= 1
        while last + 1 < len(self._messages) and _failed(self._messages[last + 1]):
            last += 1
        for message in self._messages[first:last + 1]:
            await self._set_state(message, "waiting")
        self._save()
        self._work()
        return web.json_response({"ok": True})

    async def _away_route(self, request: web.Request) -> web.Response:
        """POST /chat/away {on}: he's away from home, or back."""
        self._away = bool((await request.json()).get("on"))
        self._save()
        logger.info(f"💬 he's {'away from home' if self._away else 'at home'} (set on the chat page)")
        await self._tell({"type": "away", "on": self._away})
        return web.json_response({"ok": True})

    async def _tell(self, event: dict) -> None:
        for ws in list(self._pages):
            try:
                await ws.send_json(event)
            except Exception:   # (a page that's just gone)
                self._pages.discard(ws)

    # ---------- her answers ----------

    def _work(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._answer_waiting())

    async def _answer_waiting(self) -> None:
        while turn := self._next_turn():
            await self._answer(turn)

    def _next_turn(self) -> list[dict]:
        """His waiting messages, as many as fit in one turn."""
        turn, photos = [], 0
        for message in self._messages:
            if message.get("state") != "waiting":
                continue
            photos += len(message["photos"])
            if turn and photos > PHOTOS_PER_TURN:
                break
            turn.append(message)
        return turn

    async def _answer(self, turn: list[dict]) -> None:
        t0 = time.monotonic()
        tags = self._tags()
        self._writing, problem = "", ""
        await self._tell({"type": "writing", "on": True})

        streamed = False

        async def on_text(piece: str) -> None:
            nonlocal streamed
            streamed = True
            await self._write(tags.feed(piece))

        try:
            photos = await asyncio.to_thread(_read_photos, [name for m in turn for name in m["photos"]])
            reply = await asyncio.wait_for(self._ask(
                "\n".join(m["text"] for m in turn if m["text"]), where=WRITING + (AWAY if self._away else ""),
                aside=_with_photos(len(photos)), photos=photos, on_text=on_text, eyes=not self._away), ANSWER_S)
            if not streamed:   # (her Home Assistant agent's answer comes whole)
                await on_text(reply)
        except Exception as e:   # (her brain failed: already in the log)
            problem = _why(e)
            logger.warning(f"💬 she couldn't answer: {e!r}")
        await self._write(tags.end())
        text, self._writing = (self._writing or "").strip(), None
        if problem and not text:
            for message in turn:
                await self._set_state(message, "failed", problem)
        else:
            for message in turn:
                await self._set_state(message, "answered")
            answer = {"id": f"her-{secrets.token_hex(8)}", "at": _now(), "from": "her", "text": text, "photos": []}
            if tags.shown:
                answer["tags"] = tags.shown
            if problem:
                answer["problem"] = "Her answer broke off here."
            self._messages.append(answer)
            await self._tell({"type": "message", "message": answer})
            logger.info(f"💬 she wrote back after {time.monotonic() - t0:.1f}s ({len(text)} characters)")
        await self._tell({"type": "writing", "on": False})
        self._save()

    async def _write(self, text: str) -> None:
        if text:
            self._writing = (self._writing or "") + text
            await self._tell({"type": "piece", "text": text})

    async def _set_state(self, message: dict, state: str, problem: str = "") -> None:
        message["state"] = state
        message.pop("problem", None)
        if problem:
            message["problem"] = problem
        await self._tell({"type": "message", "message": message})

    # ---------- what's kept ----------

    def _index(self, key) -> int | None:
        return next((n for n, m in enumerate(self._messages) if m["id"] == key), None)

    def _load(self) -> None:
        try:
            data = json.loads((CHAT_DIR / "chat.json").read_text(encoding="utf-8"))
            self._messages, self._away = list(data["messages"]), bool(data.get("away"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.warning(f"💬 the kept chat couldn't be read, so it starts empty: {e!r}")
            try:
                (CHAT_DIR / "chat.json").replace(CHAT_DIR / "chat.unreadable.json")
            except OSError:
                pass
            return
        for message in self._messages:
            if message.get("state") == "waiting":
                message["state"] = "failed"
                message["problem"] = "Lola's add-on restarted before she answered."
        logger.info(f"💬 chat page: {len(self._messages)} messages kept" + (", he's away from home" if self._away else ""))

    def _save(self) -> None:
        old, self._messages = self._messages[:-MESSAGES_KEPT], self._messages[-MESSAGES_KEPT:]
        try:
            CHAT_DIR.mkdir(parents=True, exist_ok=True)
            part = CHAT_DIR / "chat.json.part"
            part.write_text(json.dumps({"away": self._away, "messages": self._messages}, ensure_ascii=False),
                            encoding="utf-8")
            part.replace(CHAT_DIR / "chat.json")
            for name in (name for m in old for name in m["photos"]):
                (CHAT_DIR / "photos" / name).unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"💬 couldn't keep the chat: {e!r}")


def _now() -> str:
    return memory.now().isoformat(timespec="seconds")


def _failed(message: dict) -> bool:
    return message.get("state") == "failed"


def _no(message: str) -> web.Response:
    return web.json_response({"ok": False, "message": message}, status=400)


def _with_photos(count: int) -> str:
    if not count:
        return ""
    return f"(He sent {'a photo' if count == 1 else f'{count} photos'} with this, shown to you below.)\n\n"


def _write_photos(photos: dict[str, bytes]) -> None:
    if photos:
        (CHAT_DIR / "photos").mkdir(parents=True, exist_ok=True)
    for name, jpeg in photos.items():
        (CHAT_DIR / "photos" / name).write_bytes(jpeg)


def _read_photos(names: list[str]) -> list[bytes]:
    return [(CHAT_DIR / "photos" / name).read_bytes() for name in names]


def _why(error: Exception) -> str:
    """What the page says when she couldn't answer."""
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "She didn't answer in time."
    if "can see pictures" in str(error):   # (claude_brain.py's Brains.ask)
        return "She only sees photos while her direct brain is on (input_boolean.lola_direct_brain)."
    if isinstance(error, FileNotFoundError):
        return "A photo in this message is gone."
    return "She couldn't answer just now."


CHAT = Chat()
