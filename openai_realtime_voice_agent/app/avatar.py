"""Avatar page: a 3D character on a screen that moves and lip-syncs with the assistant.

A small aiohttp server (its own port) serves a web page, the user's model and
animation files from Home Assistant's media folder, and a websocket that
streams what the page needs to animate:

  {"type": "state", "phase": ..., "persona": ..., "activity": ...}   on connect
  {"type": "phase", "value": "listening" | "thinking" | "replying" | "idle"}
  {"type": "persona", "value": "<name>"}
  {"type": "wake"} / {"type": "interrupt"}
  {"type": "tag", "value": "<tag>"}                 a [tag] from the second persona's reply (mood or gesture)
  {"type": "env", "dt": 0.02, "values": [...]}       loudness of the reply audio,
                                                      one value per 20 ms, for lip-sync
  {"type": "activity", "value": "standing" | "sitting" | "dancing", "spot": ...}
                                                      what the second persona is doing
                                                      (and which sit spot she's in)

Pages send {"type": "activity", "value": ...} back when she gets there (she sits
down by herself after a quiet spell too). The hub keeps the latest, passes it on
to the other pages, gives it to pages that open later (so a reload keeps her in
her chair) and tells her (avatar_body.describe_activity).

Files live in Home Assistant's media folder under avatar/ (uploaded with
PUT /files/<name>, or copied in over Samba). Files from older versions, which
kept them in the add-on's own storage, are moved there on start.

Nothing here touches the device path: the tap copies loudness off audio frames
that are on their way to the Voice PE anyway, and every send is fire-and-forget.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import pathlib
import re
import shutil
import time
from array import array

from aiohttp import WSMsgType, web
from pipecat.frames.frames import (
    Frame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app import long_memory, memory, room_publish, work_memory
from app.active_mode import ACTIVE
from app.door import DOOR
from app.mic_test import MIC_TEST
from app.pc_link import PC_LINK
from app.watch_mode import WATCH
from app.persona import CONFIG as PERSONA
from app.work_status import WORK

logger = logging.getLogger(__name__)

STATIC_DIR = pathlib.Path(__file__).parent / "static"
UPLOAD_DIR = pathlib.Path("/media/avatar")
OLD_UPLOAD_DIR = pathlib.Path("/data/avatar")
MEDIA_DIRS = (UPLOAD_DIR, pathlib.Path("/media"))
# What she sees through Espen's phone camera: script.look_at_camera saves three
# (script.look_at_screen, his PC's screen, saves up to three too: pc_link.py)
# snapshots here, and the room's screen shows them (static/screen.js). A frame can
# only be fetched for LOOK_SERVE_S after it was taken, never later.
LOOK_FILES = tuple(pathlib.Path(f"/media/look_{n}.jpg") for n in (1, 2, 3))
LOOK_SERVE_S = 30
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
ALLOWED_SUFFIXES = {".vrm", ".fbx", ".vrma", ".glb", ".png", ".jpg", ".jpeg"}
ACTIVITIES = ("standing", "sitting", "dancing")
ENVELOPE_STEP_S = 0.02

# What the second persona's avatar can do: moods (a facial expression that stays)
# and gestures (an animation played once). The room editor saves an edited copy
# in layout.json ("actions"); until then these defaults apply. The same list
# drives the page and her instructions (avatar_body.py), so the model only
# ever hears about things the avatar can actually show.
#   mood:    "face" = [[expression, weight], ...] from the model's own expressions
#   gesture: "animation" = an animation file's name without its extension
DEFAULT_ACTIONS = [
    {"tag": "neutral", "kind": "mood", "face": [], "note": "calm, matter-of-fact"},
    {"tag": "happy", "kind": "mood", "face": [["happy", 0.55], ["relaxed", 0.4]], "note": "glad, pleased, cheerful"},
    {"tag": "smug", "kind": "mood", "face": [["Confident", 0.9]], "note": "pleased with yourself, superior, told-you-so"},
    {"tag": "teasing", "kind": "mood", "face": [["Confident", 0.6], ["relaxed", 0.4]], "note": "playfully mocking"},
    {"tag": "annoyed", "kind": "mood", "face": [["Sulk", 1]], "note": "irritated, unimpressed"},
    {"tag": "angry", "kind": "mood", "face": [["angry", 1]], "note": "really cross"},
    {"tag": "bored", "kind": "mood", "face": [["Meh", 0.9]], "note": "uninterested, whatever"},
    {"tag": "surprised", "kind": "mood", "face": [["eyeWideLeft", 1], ["eyeWideRight", 1], ["browInnerUp", 1],
                                                  ["mouthFunnel", 0.4], ["jawOpen", 0.1]], "note": "caught off guard"},
    {"tag": "shocked", "kind": "mood", "face": [["Shock", 0.8]], "note": "genuinely stunned"},
    {"tag": "sad", "kind": "mood", "face": [["Sorrow", 0.9]], "note": "sad or sympathetic"},
    {"tag": "shy", "kind": "mood", "face": [["Shy", 1], ["relaxed", 0.3]], "note": "flustered, embarrassed, complimented"},
    {"tag": "excited", "kind": "mood", "face": [["Sparkly_Eyes", 1], ["relaxed", 0.5]], "note": "thrilled, enthusiastic"},
    {"tag": "tired", "kind": "mood", "face": [["Exhausted", 0.6]], "note": "sleepy, worn out"},
    {"tag": "serious", "kind": "mood", "face": [["Serious", 0.5]], "note": "focused, explaining something important"},
    {"tag": "confused", "kind": "mood", "face": [["Guruguru_Eyes", 0.7]], "note": "puzzled, it makes no sense"},
    {"tag": "scared", "kind": "mood", "face": [["Fear", 1]], "note": "nervous, worried"},
    {"tag": "wave", "kind": "gesture", "animation": "Greeting_female", "note": "saying hi or bye"},
    {"tag": "bow", "kind": "gesture", "animation": "Quick Formal Bow", "note": "a (mock) formal bow, at your service"},
    {"tag": "peace sign", "kind": "gesture", "animation": "Peace sign", "note": "cute victory pose, nailed it"},
    {"tag": "shrug", "kind": "gesture", "animation": "Shrugging", "note": "no idea, whatever, not my problem"},
    {"tag": "thanks", "kind": "gesture", "animation": "Thankful_female", "note": "thanking someone"},
    {"tag": "loser", "kind": "gesture", "animation": "L_on_forehead", "note": "mocking someone who failed"},
    {"tag": "dejected", "kind": "gesture", "animation": "Rejected_female", "note": "turned down, disappointed"},
    {"tag": "finger guns", "kind": "gesture", "animation": "Shoot", "note": "playful bang, gotcha"},
    {"tag": "spin", "kind": "gesture", "animation": "Spin", "note": "a happy twirl"},
    {"tag": "pose", "kind": "gesture", "animation": "Model pose", "note": "posing, showing off"},
    {"tag": "show outfit", "kind": "gesture", "animation": "Show full body", "note": "showing off your outfit"},
]
# Room for [go to <a spot's name>] (spot names can be long and hold digits).
TAG = re.compile(r"\[([A-Za-z][A-Za-z0-9 _'-]{0,59})\]\s*")
UNFINISHED_TAG = re.compile(r"\[[A-Za-z0-9 _'-]{0,60}$")


def load_layout() -> dict:
    """The room editor's saved layout (room, wardrobe, colours, moods/gestures, character text)."""
    try:
        return json.loads((UPLOAD_DIR / "layout.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_layout(layout: dict) -> None:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    tmp = UPLOAD_DIR / "layout.json.part"
    tmp.write_text(json.dumps(layout, indent=1), encoding="utf-8")
    tmp.replace(UPLOAD_DIR / "layout.json")


def _mtime(path: pathlib.Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def avatar_actions() -> list[dict]:
    """The avatar's moods and gestures: the room editor's saved list, or the defaults."""
    actions = load_layout().get("actions")
    return actions if isinstance(actions, list) else DEFAULT_ACTIONS


class AvatarHub:
    """Fans phase, persona and loudness out to every open avatar page."""

    def __init__(self) -> None:
        self._clients: set[web.WebSocketResponse] = set()
        self._state = {"phase": "idle", "persona": None, "activity": "standing", "spot": None, "active": False}
        # Set by the websocket handler: refreshes the live session's instructions
        # when the editor saves new moods/gestures, and when she sits, stands or dances.
        self.on_layout_saved = None
        self.on_activity = None
        # What the hand on the avatar page (touch.js) is doing to her, or last did:
        # {"told": "Espen has a hand on your head", "ongoing": bool, "at": monotonic}.
        # on_touch(speak) is set by the websocket handler: it updates her notes and,
        # when the zone says so (speak), has her react out loud.
        self.touch = None
        self.on_touch = None

    @property
    def activity(self) -> str:
        """What the second persona's avatar is doing, as the pages last reported it."""
        return self._state["activity"]

    @property
    def spot(self) -> str | None:
        """The sit spot she's at (its id in the layout), as the pages last reported it."""
        return self._state["spot"]

    # ---------- server ----------
    async def start(self, port: int) -> None:
        await asyncio.to_thread(self._move_old_uploads)
        # (DOOR.guard: only devices Espen has let in get any of this, see door.py)
        app = web.Application(client_max_size=MAX_UPLOAD_BYTES, middlewares=[DOOR.guard])
        DOOR.add_routes(app)
        DOOR.on_removed = self.close_pages
        app.router.add_get("/", self._index)
        app.router.add_get("/static/{name}", self._static)
        app.router.add_get("/files", self._list_files)
        app.router.add_get("/files/{name}", self._file)
        app.router.add_put("/files/{name}", self._upload)
        app.router.add_delete("/files/{name}", self._delete)
        app.router.add_get("/layout", self._get_layout)
        app.router.add_get("/actions", self._get_actions)
        app.router.add_put("/layout", self._put_layout)
        app.router.add_get("/memory", self._get_memory)
        app.router.add_put("/memory", self._put_memory)
        app.router.add_get("/chatlog", self._get_chatlog)
        app.router.add_get("/memory/sort", self._get_sorting)
        app.router.add_post("/memory/sort", self._start_sorting)
        app.router.add_post("/memory/sort/try", self._try_sorting)
        app.router.add_get("/chat", self._chat_page)
        app.router.add_get("/look/{n}", self._look)
        app.router.add_get("/mictest", MIC_TEST.handle)
        app.router.add_put("/voiceprint", self._put_voiceprint)
        app.router.add_get("/pc/wait", PC_LINK.handle_wait)      # his PC (LolaPC): see pc_link.py
        app.router.add_post("/pc/reply", PC_LINK.handle_reply)
        app.router.add_post("/pc/watch", WATCH.handle_pc)          # its pictures while watching a film: watch_mode.py
        app.router.add_get("/work/memory", work_memory.get_memory)   # Lola Work: see work_memory.py
        app.router.add_post("/work/notes", work_memory.post_notes)
        app.router.add_post("/work/diary", work_memory.post_diary)
        app.router.add_post("/work/status", WORK.handle_status)       # Lola Work ↔ voice Lola: work_status.py
        app.router.add_get("/work/inbox", WORK.handle_inbox)
        app.router.add_post("/work/show", WORK.handle_show)
        app.router.add_get("/work/model", room_publish.get_model)    # her model and room plugins: room_publish.py
        app.router.add_put("/work/model/{name}", room_publish.put_model)
        app.router.add_post("/work/model/undo", room_publish.undo_model)
        app.router.add_get("/plugins", room_publish.list_plugins)
        app.router.add_get("/plugins/{name}.js", room_publish.get_plugin)
        app.router.add_put("/work/plugins/{name}", room_publish.put_plugin)
        app.router.add_post("/work/plugins/{name}/undo", room_publish.undo_plugin)
        app.router.add_delete("/work/plugins/{name}", room_publish.delete_plugin)
        app.router.add_get("/ws", self._ws)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        logger.info(f"🧍 Avatar page on port {port} (models from {self._media_dir()})")
        asyncio.create_task(self._watch_looks())

    async def close_pages(self) -> None:
        """Hang up on every open page (a device was removed: the others connect again by themselves)."""
        for ws in list(self._clients):
            await ws.close()

    @staticmethod
    def _move_old_uploads() -> None:
        """Move files from the add-on's own storage (used before 0.6.0-q22) into media/avatar."""
        if not OLD_UPLOAD_DIR.is_dir():
            return
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        for old in OLD_UPLOAD_DIR.iterdir():
            new = UPLOAD_DIR / old.name
            if not old.is_file() or old.name.endswith(".part"):
                continue
            if new.exists():
                logger.warning(f"🧍 Not moving {old.name}: media/avatar already has a file with that name")
                continue
            tmp = new.with_name(new.name + ".part")
            try:
                shutil.copyfile(old, tmp)
                tmp.replace(new)
                old.unlink()
                logger.info(f"🧍 Moved avatar file {old.name} to media/avatar")
            except OSError as e:
                tmp.unlink(missing_ok=True)
                logger.warning(f"🧍 Could not move {old.name} to media/avatar: {e!r}")

    @staticmethod
    def _media_dir() -> pathlib.Path:
        """The first folder that actually holds model files."""
        for directory in MEDIA_DIRS:
            if directory.is_dir() and any(p.suffix.lower() in ALLOWED_SUFFIXES for p in directory.iterdir()):
                return directory
        return UPLOAD_DIR

    @staticmethod
    def _upload_path(name: str) -> pathlib.Path:
        path = UPLOAD_DIR / name
        if path.parent != UPLOAD_DIR or path.suffix.lower() not in ALLOWED_SUFFIXES or name.startswith("."):
            raise web.HTTPBadRequest(text="Only .vrm, .fbx, .vrma, .glb and image files can be uploaded.")
        return path

    async def _upload(self, request: web.Request) -> web.Response:
        path = self._upload_path(request.match_info["name"])
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        size = 0
        with tmp.open("wb") as out:
            async for chunk in request.content.iter_chunked(1 << 16):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    out.close()
                    tmp.unlink(missing_ok=True)
                    raise web.HTTPRequestEntityTooLarge(max_size=MAX_UPLOAD_BYTES, actual_size=size)
                out.write(chunk)
        tmp.replace(path)
        logger.info(f"🧍 Avatar file uploaded: {path.name} ({size // 1024} KB)")
        return web.json_response({"name": path.name, "bytes": size})

    async def _delete(self, request: web.Request) -> web.Response:
        path = self._upload_path(request.match_info["name"])
        path.unlink(missing_ok=True)
        return web.json_response({"deleted": path.name})

    async def _index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "avatar.html", headers={"Cache-Control": "no-cache"})

    async def _static(self, request: web.Request) -> web.StreamResponse:
        """The page's own script modules (touch.js), next to avatar.html."""
        name = request.match_info["name"]
        if not re.fullmatch(r"[\w-]+\.js", name) or not (STATIC_DIR / name).is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC_DIR / name, headers={"Cache-Control": "no-cache",
                                                            "Content-Type": "text/javascript"})

    async def _list_files(self, request: web.Request) -> web.Response:
        directory = self._media_dir()
        names = sorted(p.name for p in directory.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_SUFFIXES) \
            if directory.is_dir() else []
        return web.json_response(names)

    async def _file(self, request: web.Request) -> web.StreamResponse:
        directory = self._media_dir()
        path = directory / request.match_info["name"]
        if path.parent != directory or path.suffix.lower() not in ALLOWED_SUFFIXES or not path.is_file():
            raise web.HTTPNotFound()
        # Files get replaced under the same name (a re-exported room, a new
        # texture), so browsers must check before reusing a cached copy; an
        # unchanged file still comes back as a cheap 304.
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    # The room layout (placed furniture, edited room objects, spots, camera),
    # written by the page's edit mode. Kept next to the uploaded files.
    async def _get_layout(self, request: web.Request) -> web.Response:
        path = UPLOAD_DIR / "layout.json"
        if not path.is_file():
            return web.json_response({})
        return web.Response(text=path.read_text(encoding="utf-8"), content_type="application/json",
                            headers={"Cache-Control": "no-cache"})

    async def _get_actions(self, request: web.Request) -> web.Response:
        # "persona": whose replies carry the tags (the page only applies them to that character);
        # "model": her avatar file: the one she published (room_publish.py), else the one in the
        # options (else the page matches it by name).
        model = room_publish.her_model_choice() or PERSONA.second_model_file or None
        return web.json_response({"actions": avatar_actions(), "defaults": DEFAULT_ACTIONS,
                                  "persona": PERSONA.second_name, "model": model})

    async def _put_layout(self, request: web.Request) -> web.Response:
        try:
            layout = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text="Layout must be JSON.")
        if not isinstance(layout, dict):
            raise web.HTTPBadRequest(text="Layout must be a JSON object.")
        save_layout(layout)
        logger.info("🧍 Avatar room layout saved")
        self.send({"type": "layout"})
        if self.on_layout_saved:
            await self.on_layout_saved()
        return web.json_response({"saved": True})

    # Her memory (memory.py): the editor's Memory section reads it and saves edits and
    # deletions; the chat log page shows every turn as it was sent to her.
    async def _get_memory(self, request: web.Request) -> web.Response:
        return web.json_response(memory.for_editor(), headers={"Cache-Control": "no-cache"})

    async def _put_memory(self, request: web.Request) -> web.Response:
        try:
            sent = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text="Memory must be JSON.")
        if not isinstance(sent, dict):
            raise web.HTTPBadRequest(text="Memory must be a JSON object.")
        try:
            now = memory.change_from_editor(sent)
        except ValueError as e:
            raise web.HTTPConflict(text=str(e))
        logger.info(f"🧠 {'deleted' if sent.get('delete') else 'edited'} {'a note' if sent.get('kind') == 'notes' else 'a diary entry'} in the room editor")
        return web.json_response(now)

    # Her nightly sorting (long_memory.py), started by hand: "Sort now" in the editor, or
    # {"from_start": true} for the first one, through everything. It runs on its own (it can
    # take minutes); GET tells how it's going (counts only).
    async def _get_sorting(self, request: web.Request) -> web.Response:
        return web.json_response(dict(long_memory.STATUS), headers={"Cache-Control": "no-store"})

    async def _start_sorting(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        from_start = isinstance(body, dict) and body.get("from_start") is True
        if long_memory.STATUS.get("running"):
            return web.json_response(dict(long_memory.STATUS, busy=True), status=409)
        logger.info(f"🧠🌙 sorting started by hand{' (from her first note)' if from_start else ''}")
        self._sorting_task = asyncio.create_task(   # (kept, so it isn't collected while it runs)
            long_memory.sort("first" if from_start else "by hand", from_start=from_start))
        await asyncio.sleep(0.2)   # (so the answer already says it's running)
        return web.json_response(dict(long_memory.STATUS))

    async def _try_sorting(self, request: web.Request) -> web.Response:
        """A test sorting of made-up notes, nothing saved (long_memory.try_sort)."""
        try:
            body = await request.json()
            return web.json_response(await long_memory.try_sort(body if isinstance(body, dict) else {}))
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        except Exception as e:
            return web.json_response({"error": f"{type(e).__name__}: {e}"[:300]}, status=502)

    async def _get_chatlog(self, request: web.Request) -> web.Response:
        return web.json_response(memory.chatlog(), headers={"Cache-Control": "no-cache"})

    async def _chat_page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "chat.html", headers={"Cache-Control": "no-cache"})

    # ---------- the camera she looks through ----------
    async def _watch_looks(self) -> None:
        """Tell the pages each time a new camera frame is saved, so the screen shows it.
        A frame counts once its file has stopped changing (not while it's being written)."""
        seen = {path: _mtime(path) for path in LOOK_FILES}
        settling: dict[pathlib.Path, float] = {}
        while True:
            await asyncio.sleep(0.25)
            for n, path in enumerate(LOOK_FILES, 1):
                stamp = _mtime(path)
                if not stamp or stamp == seen[path]:
                    continue
                if settling.get(path) != stamp:   # changed since the last look: let it finish
                    settling[path] = stamp
                    continue
                seen[path] = stamp
                if n == 1 and time.monotonic() - WORK.shown_at >= 5:   # (Lola Work's pictures log themselves)
                    logger.info("👁 she's looking " + ("at his screen" if time.monotonic() - PC_LINK.looked_at < 5
                                                       else "through the camera"))
                self.send({"type": "look", "frame": n, "v": int(stamp * 1000)})

    async def _look(self, request: web.Request) -> web.FileResponse:
        n = request.match_info["n"]
        if n not in ("1", "2", "3"):
            raise web.HTTPNotFound()
        path = LOOK_FILES[int(n) - 1]
        stamp = _mtime(path)
        if not stamp or time.time() - stamp > LOOK_SERVE_S:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "no-store"})

    async def _put_voiceprint(self, request: web.Request) -> web.Response:
        """Espen's voice prints, for active mode. (The header keeps web pages from sending one.)"""
        if "X-Voiceprint" not in request.headers:
            raise web.HTTPForbidden(text="Needs the X-Voiceprint header.")
        try:
            count = ACTIVE.save_voiceprint(await request.json())
        except (ValueError, KeyError, TypeError) as e:
            raise web.HTTPBadRequest(text=f"Not a voice print: {e}")
        logger.info(f"🎧 voice print saved ({count} prints)")
        return web.json_response({"prints": count, "available": ACTIVE.available})

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self._clients.add(ws)
        await ws.send_json({"type": "state", **self._state})
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
                if msg.type == WSMsgType.TEXT:
                    self._from_page(msg.data)
        finally:
            self._clients.discard(ws)
        return ws

    def _from_page(self, data: str) -> None:
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "touch":
            self._touched(msg)
            return
        if msg.get("type") != "activity":
            return
        value = msg.get("value")
        spot = msg.get("spot") if value == "sitting" and isinstance(msg.get("spot"), str) else None
        if value not in ACTIVITIES or (value, spot) == (self._state["activity"], self._state["spot"]):
            return
        logger.info(f"🧍 avatar is {value} now" + (f" ({spot})" if spot else ""))
        self.send({"type": "activity", "value": value, "spot": spot})
        if self.on_activity:
            asyncio.create_task(self.on_activity())

    def _touched(self, msg: dict) -> None:
        """The hand on the page touched her: {"told", "ongoing", "speak"} (see touch.js, reactions)."""
        told = msg.get("told")
        if not isinstance(told, str) or not told.strip():
            return
        self.touch = {"told": told.strip()[:200], "ongoing": bool(msg.get("ongoing")), "at": time.monotonic()}
        speak = bool(msg.get("speak"))
        logger.info(f"🖐 {self.touch['told']}" + (" (going on)" if self.touch["ongoing"] else "")
                    + (" → she says something" if speak else ""))
        if self.on_touch:
            asyncio.create_task(self.on_touch(speak))

    # ---------- sending ----------
    @property
    def has_clients(self) -> bool:
        return bool(self._clients)

    def send(self, obj: dict) -> None:
        if obj.get("type") in ("phase", "persona", "activity", "active"):
            self._state[obj["type"]] = obj.get("value")
        if obj.get("type") == "activity":
            self._state["spot"] = obj.get("spot")
        for ws in list(self._clients):
            if not ws.closed:
                asyncio.create_task(self._safe_send(ws, obj))

    @staticmethod
    async def _safe_send(ws: web.WebSocketResponse, obj: dict) -> None:
        try:
            await ws.send_json(obj)
        except Exception:
            pass

    def send_envelope(self, pcm: bytes, sample_rate: int) -> None:
        """RMS loudness (0–1) per 20 ms of 16-bit mono PCM."""
        samples = array("h")
        samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
        step = max(1, int(sample_rate * ENVELOPE_STEP_S))
        values = []
        for start in range(0, len(samples), step):
            chunk = samples[start : start + step]
            if chunk:
                values.append(round(math.sqrt(sum(x * x for x in chunk) / len(chunk)) / 32768.0, 4))
        if values:
            self.send({"type": "env", "dt": ENVELOPE_STEP_S, "values": values})


HUB = AvatarHub()


class ReplyTags:
    """Takes the "[tag]"s out of one reply that comes in pieces, and acts on them: moods and
    gestures go to the avatar pages, [remember: ...] / [forget: ...] to her memory, and what
    tag_action knows is done. Used for what she says (AvatarTags) and what she writes (chat.py).

    A tag can be split over several pieces, so an unfinished "[..." is held back until it
    closes, or the reply ends.
    """

    def __init__(self, tag_action=None) -> None:
        self._held = ""
        # Optional: given a tag's text, what it asks for as an async function (avatar_body.body_tag_action).
        self._tag_action = tag_action
        self.found = False            # there were tags
        self.shown: list[str] = []    # the moods and gestures among them

    def feed(self, piece: str) -> str:
        """The next piece; what can be said of it now."""
        text, self._held = self._held + piece, ""
        unfinished = memory.UNFINISHED_MEMORY_TAG.search(text) or UNFINISHED_TAG.search(text)
        if unfinished:
            text, self._held = text[: unfinished.start()], text[unfinished.start():]
        # [remember: ...] / [forget: ...] go to her memory (logged without the words).
        if memory.MEMORY_TAG.search(text):
            self.found = True
            text = memory.take_memory_tags(text)
        for tag in TAG.finditer(text):
            self.found = True
            value = tag.group(1).strip().lower()
            logger.info(f"🧍 tag: {value}")
            change = self._tag_action(value) if self._tag_action else None
            if change:
                asyncio.create_task(change())
            else:
                self.shown.append(value)
                HUB.send({"type": "tag", "value": value})
        return TAG.sub("", text)

    def end(self) -> str:
        """The reply is over: what was held back turned out not to be a tag."""
        held, self._held = self._held, ""
        return held


class AvatarTags(FrameProcessor):
    """Takes "[tag]" moods and gestures out of text-mode replies and sends them to the avatar pages.

    Sits right after the realtime service, so the transcript, the follow-up
    question check and the ElevenLabs voice all get the text without tags
    (ReplyTags does the work).
    """

    def __init__(self, body_tag_action=None, on_silent_reply=None) -> None:
        super().__init__()
        # Optional: given a tag's text, the outfit/colour change it asks for (avatar_body.body_tag_action).
        self._body_tag_action = body_tag_action
        self._tags = ReplyTags(body_tag_action)
        # Optional: called when a reply was only tags. Nothing gets spoken then, so
        # without it the device sat in "thinking" until the watchdog gave up.
        self._on_silent_reply = on_silent_reply
        self._spoke = False

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, LLMTextFrame):
            text = self._tags.feed(frame.text)
            if text:
                self._spoke = self._spoke or bool(text.strip())
                frame.text = text
                await self.push_frame(frame, direction)
            return
        if isinstance(frame, LLMFullResponseStartFrame):
            self._tags = ReplyTags(self._body_tag_action)
            self._spoke = False
        elif isinstance(frame, LLMFullResponseEndFrame):
            held = self._tags.end()
            if held:
                self._spoke = True
                await self.push_frame(LLMTextFrame(held), direction)
            if self._tags.found and not self._spoke and self._on_silent_reply:
                logger.info("🧍 reply was only tags → ending the turn")
                asyncio.create_task(self._on_silent_reply())
        await self.push_frame(frame, direction)


class AvatarTap(FrameProcessor):
    """Copies the loudness of outgoing reply audio to the avatar pages."""

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM and isinstance(frame, OutputAudioRawFrame) and HUB.has_clients:
            try:
                HUB.send_envelope(frame.audio, frame.sample_rate)
            except Exception as e:  # never let the avatar disturb the audio path
                logger.debug(f"avatar envelope skipped: {e!r}")
        await self.push_frame(frame, direction)
