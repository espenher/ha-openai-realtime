"""Lola's cameras: Espen's phone, and the room webcam.

The camera page (static/camera.html) is a tab of the add-on's panel in Home Assistant ("Lola" in
the sidebar, in the HA app too), next to the chat page (chat.py). They're served on the ingress port only, so only someone
logged in to Home Assistant reaches it, and only through Home Assistant.

Phone
- Live view: while the page is open with live view on, the phone keeps its camera running and
  she can look through it. Nothing is sent until she looks; then the page sends one picture.
  (Browsers only give a page the camera on a secure address, so live view needs Home
  Assistant's https address, e.g. the Nabu Casa one. Photos work on any address.)
- Photos: he can send her a photo, with a note if he likes. She reacts to it at once
  (on_photo, set by websocket_handler); while it's new it's also what she sees when she
  looks through the phone.

Webcam (the room webcam)
- With her eyes set up (eyes.py: the room camera), that's the room camera; else from a
  camera entity in Home Assistant (option lola_webcam_entity: any camera integration), else
  from a USB webcam on his PC (LolaPC wakes it for one picture).
- She can only look while its switch (option lola_webcam_switch, default
  input_boolean.lola_webcam) is on. He can turn it on and off on the page, and preview it
  there without her seeing.

Every look is saved as the look files her room's screen shows (/media/look_N.jpg), and the
page is told she looked (the phone card says "She's looking"). The page doesn't show what
she saw, and nothing here keeps it.

Watch together (watch_mode.py): the page starts and stops it, sets how chatty she is, which
camera watches the TV, and the TV's four corners in that camera's picture (for the room
camera also turning it to the TV: watch_room.py), and shows the newest picture she got.

Her direct brain looks with look_with_frames() (claude_brain.py's look_through_camera).
"""

from __future__ import annotations

import asyncio
import base64
import io
import itertools
import json
import logging
import os
import pathlib
import time
from typing import Awaitable, Callable

import aiohttp
from aiohttp import WSMsgType, web

from app import ha_agent, show_notes
from app.chat import CHAT
from app.door import DOOR
from app.eyes import EYES
from app.pc_link import PC_LINK, save_look_files
from app.watch_mode import CHATTINESS, PLACES, TV_CAMERAS, WATCH
from app.watch_room import ROOM_TV

try:
    from PIL import Image, ImageOps
except ImportError:   # (only used to make big pictures smaller)
    Image = ImageOps = None

logger = logging.getLogger(__name__)

CAMERA_NAMES = ("phone", "webcam")
PAGE = pathlib.Path(__file__).parent / "static" / "camera.html"
INGRESS_FROM = {"172.30.32.2"}   # the Supervisor's ingress proxy: nobody else gets these pages
WEBCAM_ENTITY = os.environ.get("LOLA_WEBCAM_ENTITY", "").strip()
WEBCAM_SWITCH = os.environ.get("LOLA_WEBCAM_SWITCH", "").strip() or "input_boolean.lola_webcam"
SNAP_S = 6.0          # how long a look waits for the phone
WEBCAM_S = 10.0       # ... for the webcam (a USB webcam takes a moment to wake up)
PHOTO_NEW_S = 120     # a photo she hasn't seen yet, this new, comes before live view
PHOTO_KEEP_S = 600    # after this a photo is forgotten
LONGEST_SIDE = 1568   # bigger pictures are made smaller (Claude would anyway)
NOTE_CHARS = 500

# What she's told when she can't look (also shown on the page).
PHONE_CLOSED = ("Espen's phone camera isn't open. He can open the Camera tab of \"Lola\" in the Home "
                "Assistant app and turn on live view, or send you a photo from there.")


class Cameras:
    def __init__(self) -> None:
        self._pages: set[web.WebSocketResponse] = set()
        self._live: list[web.WebSocketResponse] = []      # pages with live view on, newest last
        self._replies: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._photo: tuple[float, bytes] | None = None    # (time.time(), jpeg)
        self._photo_seen = False
        self._allow = INGRESS_FROM | set(filter(None, os.environ.get("CAMERA_ALLOW", "").split(",")))
        # Espen sent a photo: (jpeg, his note) → how showing it to her went ("ok..." if she saw it).
        self.on_photo: Callable[[bytes, str], Awaitable[str]] | None = None

    # ---------- the page's server ----------

    async def start(self) -> None:
        port = await self._port()
        if not port:
            logger.info("📷 no ingress port, so there's no camera page")
            return
        app = web.Application(middlewares=[self._only_ingress], client_max_size=16 * 1024 * 1024)
        app.router.add_get("/", self._page)
        app.router.add_get("/panel.js", self._panel_js)
        app.router.add_get("/ws", self._ws)
        app.router.add_get("/status", self._status_route)
        app.router.add_post("/photo", self._photo_route)
        app.router.add_post("/webcam", self._webcam_route)
        app.router.add_post("/preview", self._preview_route)
        app.router.add_post("/watch", self._watch_route)
        app.router.add_post("/watch/settings", self._watch_settings_route)
        app.router.add_post("/watch/episode", self._watch_episode_route)
        app.router.add_post("/watch/cut", self._watch_cut_route)
        app.router.add_get("/watch/newest.jpg", self._watch_newest_route)
        app.router.add_post("/watch/room/picture", self._room_picture_route)
        app.router.add_post("/watch/room/turn", self._room_turn_route)
        app.router.add_get("/eyes", self._eyes_route)
        app.router.add_post("/eyes/tune", self._eyes_tune_route)
        app.router.add_post("/eyes/measure", self._eyes_measure_route)
        app.router.add_get("/eyes/onvif", self._eyes_onvif_route)
        app.router.add_get("/eyes/places", self._places_route)
        app.router.add_post("/eyes/places", self._places_change_route)
        app.router.add_get("/shows", self._shows_route)
        app.router.add_post("/shows", self._shows_change_route)
        app.router.add_get("/door", self._door_route)
        app.router.add_post("/door", self._door_answer_route)
        CHAT.add_routes(app, shrink=_smaller)   # the chat page (chat.py)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        logger.info(f"📷 camera and chat pages on ingress port {port} (\"Lola\" in Home Assistant); webcam: "
                    + (WEBCAM_ENTITY or "on his PC (LolaPC)") + f", switch {WEBCAM_SWITCH}")

    async def _port(self) -> int:
        """The ingress port the Supervisor picked for us (host network: config says 0)."""
        if os.environ.get("CAMERA_PORT"):   # (tests)
            return int(os.environ["CAMERA_PORT"])
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            return 0
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                async with http.get("http://supervisor/addons/self/info",
                                    headers={"Authorization": f"Bearer {token}"}) as r:
                    data = await r.json()
            return int((data.get("data") or {}).get("ingress_port") or 0)
        except Exception as e:
            logger.warning(f"📷 couldn't ask the Supervisor for the ingress port: {e!r}")
            return 0

    @web.middleware
    async def _only_ingress(self, request: web.Request, handler):
        if request.remote not in self._allow:
            return web.Response(status=403, text="Only through Home Assistant.")
        return await handler(request)

    async def _page(self, request: web.Request) -> web.Response:
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    async def _panel_js(self, request: web.Request) -> web.Response:
        """What the camera page and the chat page share (static/panel.js)."""
        return web.FileResponse(PAGE.parent / "panel.js", headers={"Cache-Control": "no-cache"})

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=12 * 1024 * 1024)
        await ws.prepare(request)
        self._pages.add(ws)
        try:
            await ws.send_json(await self.status())
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                if data.get("type") == "live":
                    self._set_live(ws, bool(data.get("on")))
                elif data.get("type") == "frame":
                    future = self._replies.pop(data.get("id"), None)
                    if future is not None and not future.done():
                        future.set_result(data)
        finally:
            self._pages.discard(ws)
            self._set_live(ws, False)
        return ws

    def _set_live(self, ws: web.WebSocketResponse, on: bool) -> None:
        was = bool(self._live)
        if ws in self._live:
            self._live.remove(ws)
        if on:
            self._live.append(ws)
        if bool(self._live) != was:
            logger.info("📷 his phone camera is open (live view)" if self._live else "📷 his phone camera is closed")
            asyncio.create_task(self._send_status())

    async def _status_route(self, request: web.Request) -> web.Response:
        return web.json_response(await self.status())

    async def _photo_route(self, request: web.Request) -> web.Response:
        """POST /photo (form: photo, note): Espen shows her a photo."""
        form = await request.post()
        field = form.get("photo")
        if field is None or not hasattr(field, "file"):
            return web.json_response({"ok": False, "message": "No photo came."}, status=400)
        try:
            jpeg = await asyncio.to_thread(_smaller, field.file.read())
        except ValueError as e:
            return web.json_response({"ok": False, "message": str(e)}, status=400)
        note = str(form.get("note") or "").strip()[:NOTE_CHARS]
        self._photo, self._photo_seen = (time.time(), jpeg), False
        logger.info(f"📷 a photo from his phone ({len(jpeg) // 1024} KB"
                    + (f", with a note of {len(note)} characters)" if note else ")"))
        if self.on_photo is None:
            return web.json_response({"ok": True, "message": "Sent. She sees it when she looks through your phone."})
        try:
            result = await self.on_photo(jpeg, note)
        except Exception as e:
            logger.warning(f"📷 showing her the photo failed: {e!r}")
            result = "failed"
        if result.startswith("ok") or result == "quiet":   # (quiet: she saw it and said nothing)
            self._photo_seen = True
            await self.note_seen("phone", [jpeg])
            return web.json_response({"ok": True, "message": "She's seen it."})
        logger.info(f"📷 she didn't get to see the photo: {result}")
        return web.json_response({"ok": False, "message": _photo_problem(result)})

    async def _webcam_route(self, request: web.Request) -> web.Response:
        """POST /webcam {on}: Espen turns the webcam's switch on or off."""
        on = bool((await request.json()).get("on"))
        domain = WEBCAM_SWITCH.split(".", 1)[0]
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
                async with http.post(f"{ha_agent.HA_API}/services/{domain}/turn_{'on' if on else 'off'}",
                                     json={"entity_id": WEBCAM_SWITCH}, headers=ha_agent._headers()) as r:
                    ok = r.status < 300
        except Exception as e:
            logger.warning(f"📷 couldn't switch the webcam: {e!r}")
            ok = False
        if ok:
            logger.info(f"📷 webcam switched {'on' if on else 'off'} on the camera page")
        status = await self.status()
        await self._send_status(status)
        return web.json_response(status, status=200 if ok else 502)

    async def _preview_route(self, request: web.Request) -> web.Response:
        """POST /preview: the webcam's picture now, for Espen only (she doesn't get it)."""
        if EYES.configured:   # (the room camera)
            return await self._room_picture_route(request)
        result, frames = await self._webcam(for_her=False)
        if not frames:
            return web.json_response({"ok": False, "message": result.get("reason") or "No picture."})
        return web.Response(body=frames[0], content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def _watch_route(self, request: web.Request) -> web.Response:
        """POST /watch {on, where, title} | {forget}: Espen starts or stops watching together, or
        forgets the film he stopped (the next start is a new film)."""
        data = await request.json()
        if data.get("forget"):
            await WATCH.forget()
            ok, message = True, "The next start is a new film."
        elif data.get("on"):
            where = data.get("where") if data.get("where") in PLACES else None
            ok, message = await WATCH.start(where, str(data.get("title") or ""))
        else:
            await WATCH.stop("Espen stopped it on the camera page")
            ok, message = True, "Stopped. Starting again within three hours carries on from here."
        return web.json_response({"ok": ok, "message": message, **await self.status()})

    async def _watch_episode_route(self, request: web.Request) -> web.Response:
        """POST /watch/episode {number}: Espen says the next episode starts (its number if he gives one)."""
        try:
            data = await request.json()
        except ValueError:
            data = {}
        number = data.get("number") if isinstance(data, dict) else None
        try:
            number = int(number) if number not in (None, "") else None
        except (TypeError, ValueError):
            number = None
        if not WATCH.on:
            return web.json_response({"ok": False, "message": "Not watching now.", **await self.status()})
        said = await WATCH.mark_episode(number, starts_now=True)
        return web.json_response({"ok": True, "message": said.replace("Your recap", "Her recap")
                                  .replace("your notes", "her notes"), **await self.status()})

    async def _watch_settings_route(self, request: web.Request) -> web.Response:
        """POST /watch/settings {chattiness, tv_camera, corners | whole, room_corners | room_whole,
        subtitles}. The room camera's corners are saved with where it points now (the TV's view)."""
        data = await request.json()
        room = data.get("room_corners") is not None or bool(data.get("room_whole"))
        WATCH.change(chattiness=data.get("chattiness") if data.get("chattiness") in CHATTINESS else None,
                     corners=data.get("corners"), whole=bool(data.get("whole")),
                     tv_camera=data.get("tv_camera") if data.get("tv_camera") in TV_CAMERAS else None,
                     room_corners=data.get("room_corners"), room_whole=bool(data.get("room_whole")),
                     room_view=await EYES.position() if room else None,
                     subtitles=data.get("subtitles") if isinstance(data.get("subtitles"), bool) else None)
        status = await self.status()
        await self._send_status(status)
        return web.json_response(status)

    async def _watch_cut_route(self, request: web.Request) -> web.Response:
        """POST /watch/cut {corners}: the webcam picture cut out by these corners, as she'd get
        it while watching (for Espen only: she doesn't get it)."""
        data = await request.json()
        if WATCH.camera() == "room":
            jpeg, problem = await ROOM_TV.cut_for_page(data.get("corners"))
            if jpeg is None:
                return web.json_response({"ok": False, "message": problem})
            return web.Response(body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "no-store"})
        if WEBCAM_ENTITY:
            return web.json_response({"ok": False, "message": "Watching the TV needs the room camera or the USB webcam on your PC."})
        if not PC_LINK.connected:
            return web.json_response({"ok": False, "message": "Lola PC isn't running on your PC."})
        reply = await PC_LINK.ask({"what": "webcam", "for": "espen", "corners": data.get("corners")}, WEBCAM_S)
        if reply is None or reply.get("error") or reply.get("what") != "webcam":
            message = ("Your PC didn't answer in time." if reply is None else str(reply.get("error") or
                       "Lola PC on your PC is an older version: restart it."))[:300]
            return web.json_response({"ok": False, "message": message})
        try:
            jpeg = base64.b64decode((reply.get("frames") or [""])[0])
        except (ValueError, TypeError):
            jpeg = b""
        if not jpeg.startswith(b"\xff\xd8"):
            return web.json_response({"ok": False, "message": "No picture came from the webcam."})
        return web.Response(body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def _watch_newest_route(self, request: web.Request) -> web.Response:
        jpeg = WATCH.newest_picture()
        if jpeg is None:
            raise web.HTTPNotFound()
        return web.Response(body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def _room_picture_route(self, request: web.Request) -> web.Response:
        """POST /watch/room/picture: the room camera's picture now, for Espen only (she doesn't
        get it): to point it at the TV and set the corners."""
        jpeg, problem = await EYES.still()
        if jpeg is None:
            return web.json_response({"ok": False, "message": problem})
        return web.Response(body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def _room_turn_route(self, request: web.Request) -> web.Response:
        """POST /watch/room/turn {pan, tilt}: turn the room camera by this much (degrees: right
        and up are positive), to point it at the TV."""
        try:
            data = await request.json()
            pan = max(-90.0, min(90.0, float(data.get("pan") or 0)))
            tilt = max(-45.0, min(45.0, float(data.get("tilt") or 0)))
        except (ValueError, TypeError):
            return web.json_response({"ok": False, "message": "Say how far: pan and tilt in degrees."}, status=400)
        return web.json_response(await EYES.page_turn(pan, tilt))

    # Her places and walls in the room (eyes.py): names and directions, no pictures.

    async def _places_route(self, request: web.Request) -> web.Response:
        return web.json_response(EYES.places_for_page(), headers={"Cache-Control": "no-store"})

    async def _places_change_route(self, request: web.Request) -> web.Response:
        """POST /eyes/places {do: save | delete | wall | delete_wall | turn_to | realign | moved |
        bring_back | settings, ...} (eyes.Eyes.from_page)."""
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "message": "Not JSON."}, status=400)
        ok, message = await EYES.from_page(body if isinstance(body, dict) else {})
        return web.json_response({"ok": ok, "message": message, **EYES.places_for_page()})

    # The lock on her page (door.py): which devices are in, and which ask to be.

    async def _shows_route(self, request: web.Request) -> web.Response:
        """GET /shows: her notes on what they've watched (Espen only: to fix or delete them)."""
        return web.json_response({"shows": show_notes.for_page()}, headers={"Cache-Control": "no-store"})

    async def _shows_change_route(self, request: web.Request) -> web.Response:
        """POST /shows {do: save, id, title, notes} | {do: delete, id} |
        {do: save_episode, id, episode, number, recap} | {do: delete_episode, id, episode}."""
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"ok": False, "message": "Not JSON."}, status=400)
        ok, message = show_notes.change_from_page(body if isinstance(body, dict) else {})
        if ok and WATCH.title:
            WATCH._find_notes()   # (the film on now may be the one changed)
        return web.json_response({"ok": ok, "message": message, "shows": show_notes.for_page()})

    async def _door_route(self, request: web.Request) -> web.Response:
        return web.json_response(DOOR.status())

    async def _door_answer_route(self, request: web.Request) -> web.Response:
        """POST /door {do: let_in | refuse | remove, id}"""
        try:
            sent = await request.json()
            do, device = sent["do"], str(sent["id"])
        except (ValueError, KeyError, TypeError):
            return web.json_response({"ok": False, "message": "Nothing to do."}, status=400)
        ok = DOOR.remove(device) if do == "remove" else DOOR.answer(device, do == "let_in")
        return web.json_response({"ok": ok, **DOOR.status()})

    # Her eyes (eyes.py), for checking the camera's numbers: numbers only, never a picture.

    async def _eyes_route(self, request: web.Request) -> web.Response:
        return web.json_response(EYES.status())

    async def _eyes_tune_route(self, request: web.Request) -> web.Response:
        """POST /eyes/tune {name: number}: change some of eyes.TUNING."""
        try:
            return web.json_response(EYES.set_tune(await request.json()))
        except (ValueError, TypeError) as e:
            return web.json_response({"ok": False, "message": str(e)}, status=400)

    async def _eyes_measure_route(self, request: web.Request) -> web.Response:
        """POST /eyes/measure {axis?, mode?, distance?, speed?, seconds?, back?}: turn a little
        each way, and say how far the picture moved (eyes.Eyes.measure)."""
        try:
            opts = await request.json() if request.can_read_body else {}
        except ValueError:
            opts = {}
        return web.json_response(await EYES.measure(opts if isinstance(opts, dict) else {}))

    async def _eyes_onvif_route(self, request: web.Request) -> web.Response:
        """GET /eyes/onvif: can the camera's own ONVIF be reached, and where it says it points."""
        return web.json_response(await EYES.onvif_check())

    # ---------- what the page is told ----------

    async def status(self) -> dict:
        return {
            "type": "status",
            "phone": {"live": bool(self._live), "photo_age": self._photo_age()},
            "webcam": {"source": "eyes" if EYES.configured else "ha" if WEBCAM_ENTITY else "pc",
                       "entity": EYES.entity if EYES.configured else WEBCAM_ENTITY,
                       "turns": EYES.turning is not None,
                       "pc": PC_LINK.connected, "switch": WEBCAM_SWITCH, "allowed": await self._switch_state()},
            "watch": WATCH.status(),
        }

    async def _send_status(self, status: dict | None = None) -> None:
        if self._pages:
            await self._broadcast(status or await self.status())

    async def _broadcast(self, message: dict) -> None:
        for ws in list(self._pages):
            try:
                await ws.send_json(message)
            except Exception:
                pass

    async def note_seen(self, camera: str, frames: list[bytes]) -> None:
        """She saw these: her room's screen shows them, and the page is told she looked."""
        try:
            await asyncio.to_thread(save_look_files, frames)
        except OSError as e:
            logger.warning(f"📷 couldn't save the look files: {e!r}")
        await self._broadcast({"type": "looked", "camera": camera, "at": int(time.time() * 1000)})

    # ---------- her looking ----------

    async def look_with_frames(self, camera: str) -> tuple[dict, list[bytes]]:
        """She looks through a camera (one of CAMERA_NAMES). Returns (what happened, the JPEGs):
        ok true with camera and kind (live, photo + age_s, webcam), or ok false and a reason
        she can say."""
        camera = camera if camera in CAMERA_NAMES else "phone"
        result, frames = await (self._phone() if camera == "phone" else self._webcam(for_her=True))
        if frames:
            await self.note_seen(camera, frames)
        return result, frames

    async def _phone(self) -> tuple[dict, list[bytes]]:
        age = self._photo_age()
        if age is not None and age < PHOTO_NEW_S and not self._photo_seen:
            return self._use_photo(age)
        if self._live:
            jpeg, problem = await self._snap()
            if jpeg:
                logger.info("📷 she looks through his phone (live)")
                return {"ok": True, "camera": "phone", "kind": "live"}, [jpeg]
            if age is None:
                return {"ok": False, "camera": "phone", "reason": problem}, []
        if age is not None:
            return self._use_photo(age)
        return {"ok": False, "camera": "phone", "reason": PHONE_CLOSED}, []

    def _use_photo(self, age: float) -> tuple[dict, list[bytes]]:
        self._photo_seen = True
        logger.info(f"📷 she looks at the photo from his phone ({age:.0f}s old)")
        return {"ok": True, "camera": "phone", "kind": "photo", "age_s": round(age)}, [self._photo[1]]

    def _photo_age(self) -> float | None:
        if self._photo is None:
            return None
        age = time.time() - self._photo[0]
        if age > PHOTO_KEEP_S:
            self._photo = None
            return None
        return age

    async def _snap(self) -> tuple[bytes | None, str]:
        """One picture from the newest page with live view on."""
        ws = self._live[-1]
        job_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._replies[job_id] = future
        try:
            await ws.send_json({"type": "snap", "id": job_id})
            reply = await asyncio.wait_for(future, SNAP_S)
        except (asyncio.TimeoutError, ConnectionError, RuntimeError):
            self._replies.pop(job_id, None)
            return None, "Espen's phone didn't answer in time."
        if reply.get("error"):
            return None, f"Espen's phone couldn't take a picture ({str(reply['error'])[:200]})."
        try:
            jpeg = base64.b64decode(reply.get("jpeg") or "")
        except (ValueError, TypeError):
            jpeg = b""
        if not jpeg.startswith(b"\xff\xd8"):
            return None, "No picture came from Espen's phone."
        return jpeg, ""

    async def _webcam(self, for_her: bool) -> tuple[dict, list[bytes]]:
        if for_her:
            state = await self._switch_state()
            if state != "on":
                reason = ("The webcam is switched off, so you can't look through it right now." if state == "off" else
                          f"The webcam's switch ({WEBCAM_SWITCH}) isn't set up in Home Assistant, so you can't look through it.")
                return {"ok": False, "camera": "webcam", "reason": reason}, []
        jpeg, problem = await (self._ha_snapshot() if WEBCAM_ENTITY else self._pc_webcam(for_her))
        if not jpeg:
            return {"ok": False, "camera": "webcam", "reason": problem}, []
        try:
            jpeg = await asyncio.to_thread(_smaller, jpeg)
        except ValueError as e:
            return {"ok": False, "camera": "webcam", "reason": str(e)}, []
        if for_her:
            logger.info("📷 she looks through the webcam" + (f" ({WEBCAM_ENTITY})" if WEBCAM_ENTITY else " (on his PC)"))
        return {"ok": True, "camera": "webcam", "kind": "webcam"}, [jpeg]

    async def _ha_snapshot(self) -> tuple[bytes | None, str]:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=WEBCAM_S)) as http:
                async with http.get(f"{ha_agent.HA_API}/camera_proxy/{WEBCAM_ENTITY}",
                                    headers=ha_agent._headers()) as r:
                    if r.status != 200:
                        return None, f"The webcam ({WEBCAM_ENTITY}) gave no picture (HTTP {r.status})."
                    return await r.read(), ""
        except Exception as e:
            logger.warning(f"📷 couldn't get a picture from {WEBCAM_ENTITY}: {e!r}")
            return None, "The webcam didn't answer."

    async def _pc_webcam(self, for_her: bool) -> tuple[bytes | None, str]:
        if not PC_LINK.connected:
            return None, "The webcam is on Espen's PC, and his PC app (LolaPC) isn't running."
        reply = await PC_LINK.ask({"what": "webcam", "for": "her" if for_her else "espen"}, WEBCAM_S)
        if reply is None:
            return None, "Espen's PC didn't answer in time."
        if reply.get("error"):
            return None, str(reply["error"])[:300]
        if reply.get("what") != "webcam":   # (an older LolaPC answers every job with his screen)
            return None, "LolaPC on Espen's PC is an older version without the webcam."
        try:
            frames = [base64.b64decode(f) for f in reply.get("frames") or []]
        except (ValueError, TypeError):
            frames = []
        if not frames:
            return None, "No picture came from the webcam."
        return frames[0], ""

    async def _switch_state(self) -> str:
        """The webcam switch: on, off, missing (no such entity) or unknown (couldn't ask)."""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
                async with http.get(f"{ha_agent.HA_API}/states/{WEBCAM_SWITCH}", headers=ha_agent._headers()) as r:
                    if r.status == 404:
                        return "missing"
                    if r.status != 200:
                        return "unknown"
                    state = (await r.json()).get("state")
        except Exception:
            return "unknown"
        return state if state in ("on", "off") else "missing"


def _smaller(data: bytes) -> bytes:
    """A JPEG no bigger than LONGEST_SIDE, the right way up. Without Pillow, JPEGs go as they are."""
    if Image is None:
        if not data.startswith(b"\xff\xd8"):
            raise ValueError("That isn't a JPEG picture.")
        return data
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception:
        raise ValueError("That picture couldn't be read.")
    upright = image.getexif().get(0x0112, 1) in (0, 1)   # (EXIF orientation: no turning needed)
    if upright and max(image.size) <= LONGEST_SIDE and data.startswith(b"\xff\xd8") and image.mode in ("RGB", "L"):
        return data
    image = ImageOps.exif_transpose(image)
    image.thumbnail((LONGEST_SIDE, LONGEST_SIDE))
    out = io.BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue()


def _photo_problem(result: str) -> str:
    """What the page says when she didn't get to see his photo (_say_unprompted's answers)."""
    if result == "busy":
        return "She's busy right now. Ask her to look at it: it's waiting for her for a few minutes."
    if result == "no device connected":
        return "Her speaker isn't connected. Ask her to look at it later: it waits a few minutes."
    if result == "direct brain off":
        return "She only sees photos while her direct brain is on (input_boolean.lola_direct_brain)."
    if result == "not her":
        return "She isn't the one answering right now."
    return f"She couldn't look at it ({result}). Ask her to look at it: it waits a few minutes."


CAMERAS = Cameras()
WATCH.on_change = CAMERAS._send_status   # (the page shows how watching goes)
