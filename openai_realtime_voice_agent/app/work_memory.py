"""Her memory for Lola Work (work mode on Espen's PC: Documents\\HomeLab\\LolaPC\\work).

So she's the same Lola there, the worker shares her memory (memory.py):
  GET  /work/memory  at the start of a job: the same memory text a new conversation
                     here gets (time, notes, recent diary, how to remember), and the
                     diary request it sends when the job ends
  POST /work/notes   {"remember": [...], "forget": [...]}: the [remember: ...] /
                     [forget: ...] tags from what she wrote while working
  POST /work/diary   {"text": ...}: her answer to the diary request (tags in it become
                     notes; "nothing" means no entry). Also counts as having talked.

Logged without the words, like the tags here.
"""

from __future__ import annotations

import logging

from aiohttp import web

from app import memory

logger = logging.getLogger(__name__)

MAX_ITEMS = 20        # notes per request
MAX_DIARY_CHARS = 4000


async def get_memory(request: web.Request) -> web.Response:
    logger.info("🧠 Lola Work fetched her memory")
    return web.json_response({"context": memory.context(), "diary_request": memory.DIARY_REQUEST},
                             headers={"Cache-Control": "no-cache"})


async def post_notes(request: web.Request) -> web.Response:
    sent = await _json(request)
    remembered = forgotten = 0
    for text in _texts(sent.get("remember")):
        remembered += memory.remember(text)
    for words in _texts(sent.get("forget")):
        forgotten += memory.forget(words)
    logger.info(f"🧠 Lola Work: {remembered} note(s) remembered, {forgotten} forgotten")
    return web.json_response({"remembered": remembered, "forgotten": forgotten})


async def post_diary(request: web.Request) -> web.Response:
    sent = await _json(request)
    text = sent.get("text")
    if not isinstance(text, str):
        raise web.HTTPBadRequest(text="text missing")
    written = memory.add_diary(text[:MAX_DIARY_CHARS])
    memory.touch_talked()
    logger.info("🧠 Lola Work: diary entry " + ("written" if written else "skipped (nothing to write)"))
    return web.json_response({"written": written})


async def _json(request: web.Request) -> dict:
    try:
        sent = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="not JSON")
    if not isinstance(sent, dict):
        raise web.HTTPBadRequest(text="expected an object")
    return sent


def _texts(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v.strip()][:MAX_ITEMS]
