"""The lock on Lola's page and on the voice link: only Espen's own devices get in.

The page (avatar.py: her room, the chat, her memory, what his PC programs use)
  Every device has its own key. A device without one gets only the door page (static/door.html),
  which shows a short code. Espen lets it in from "Lola" → Camera in Home Assistant (cameras.py,
  Devices), where the same code is shown, and can remove it there again.
  - A browser keeps its key in a cookie. His PC programs (LolaPC/lola_door.py) send it as X-Lola-Key.
  - Only a hash of each key is stored here.
  - A request from another web page (a different Origin) is refused, key or not.

The voice link (the Voice PE's websocket)
  Its firmware can't hold a key, so the device is known by its network card's address (MAC), which
  Home Assistant has for every voice device added to it. Anything else is refused before it can
  say anything, and before it can push the Voice PE off the line.

The add-on option lola_door_lock turns all of this off.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import re
import secrets
import time
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

logger = logging.getLogger(__name__)

FILE = pathlib.Path(os.environ.get("DOOR_FILE", "/data/door.json"))
ARP_FILE = pathlib.Path("/proc/net/arp")   # which network card has which address (host network)
PAGE = pathlib.Path(__file__).parent / "static" / "door.html"

COOKIE = "lola_door"
KEY_HEADER = "X-Lola-Key"          # a program's key
ASK_HEADER = "X-Lola-Door"         # on every POST /door/...: another web page can't send it
COOKIE_S = 400 * 24 * 3600         # (the longest a browser keeps one; renewed at every visit)
ASK_S = 10 * 60                    # how long a code counts
WAITING_S = 90                     # a device that hasn't asked "am I in yet?" for this long has given up
MAX_ASKING, MAX_EACH = 12, 4       # devices asking at once, and from one address
SEEN_SAVE_S = 3600                 # "last seen" is saved this often
VOICE_ASK_S = 20                   # Home Assistant is asked for the voice devices at most this often
REFUSED_LOG_S = 600                # the same stranger is logged this often

OPEN = {"/door", "/door/ask", "/door/wait"}         # what a device without a key can reach
CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"    # (no 0/O or 1/I)


class Door:
    def __init__(self, file: pathlib.Path = FILE) -> None:
        self.locked = os.environ.get("LOLA_DOOR_LOCK", "true").strip().lower() != "false"
        self._file = file
        self._asking: dict[str, dict] = {}        # id → {ticket, code, name, program, address, at, polled, state}
        self.on_removed = None                    # async (): a device was removed (avatar.py hangs up the open pages)
        self._logged: dict[str, float] = {}       # address → when its refusal was last logged
        self._voice_asked_at = -VOICE_ASK_S
        self._saved_at = time.monotonic()
        saved = self._load()
        self._devices: dict[str, dict] = saved.get("devices", {})     # id → {name, program, hash, address, added, seen}
        self._voice: dict[str, str] = saved.get("voice", {})          # MAC → the voice device's name

    def _load(self) -> dict:
        try:
            saved = json.loads(self._file.read_text(encoding="utf-8"))
            return saved if isinstance(saved, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            logger.warning(f"🚪 the list of devices couldn't be read, so they have to ask again: {e!r}")
            return {}

    def _save(self) -> None:
        self._saved_at = time.monotonic()
        try:
            tmp = self._file.with_name(self._file.name + ".part")
            tmp.write_text(json.dumps({"devices": self._devices, "voice": self._voice}), encoding="utf-8")
            tmp.replace(self._file)
        except OSError as e:
            logger.warning(f"🚪 the list of devices couldn't be saved: {e!r}")

    # ---------- the page: who gets in ----------

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/door", self._door_page)
        app.router.add_get("/door/me", self._me_route)        # (behind the lock: it answers those who are in)
        app.router.add_post("/door/ask", self._ask_route)
        app.router.add_post("/door/wait", self._wait_route)

    @web.middleware
    async def guard(self, request: web.Request, handler):
        """In front of every page and route of the avatar server."""
        if not self.locked:
            return await handler(request)
        if self._from_elsewhere(request):
            return web.json_response({"error": "Not from another web page."}, status=403)
        if request.path in OPEN:
            return await handler(request)
        key = request.headers.get(KEY_HEADER) or request.cookies.get(COOKIE, "")
        device = self._device(key)
        if device is None:
            self._log_refused(request.remote or "?", f"asked for {request.path[:60]!r}")
            if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
                return self._page(status=401)
            return web.json_response({"error": "This device hasn't been let in."}, status=401)
        self._seen(device, request.remote)
        response = await handler(request)
        if request.path == "/" and request.cookies.get(COOKIE) and not response.prepared:
            self._give_cookie(response, key)   # (so it doesn't run out while it's used)
        return response

    @staticmethod
    def _from_elsewhere(request: web.Request) -> bool:
        origin = request.headers.get("Origin")
        return origin is not None and urlsplit(origin).netloc.lower() != request.host.lower()

    def _device(self, key: str) -> dict | None:
        if not key:
            return None
        hashed = _hash(key)
        return next((d for d in self._devices.values() if secrets.compare_digest(d["hash"], hashed)), None)

    def _seen(self, device: dict, address: str | None) -> None:
        device["seen"], device["address"] = int(time.time()), address or ""
        if time.monotonic() - self._saved_at > SEEN_SAVE_S:
            self._save()

    @staticmethod
    def _give_cookie(response: web.StreamResponse, key: str) -> None:
        response.set_cookie(COOKIE, key, max_age=COOKIE_S, httponly=True, samesite="Lax", path="/")

    @staticmethod
    def _page(status: int = 200) -> web.Response:
        return web.Response(text=PAGE.read_text(encoding="utf-8"), content_type="text/html", status=status,
                            headers={"Cache-Control": "no-store"})

    async def _door_page(self, request: web.Request) -> web.Response:
        return self._page()

    async def _me_route(self, request: web.Request) -> web.Response:
        return web.json_response({"in": True})

    # ---------- the page: asking to be let in ----------

    async def _ask_route(self, request: web.Request) -> web.Response:
        """POST /door/ask {name?}: a device asks. It gets a code to show, and a ticket to wait with."""
        sent = await self._sent(request)
        self._forget_old()
        address = request.remote or "?"
        if len(self._asking) >= MAX_ASKING or sum(a["address"] == address for a in self._asking.values()) >= MAX_EACH:
            raise web.HTTPTooManyRequests(text="Too many devices are asking right now. Try again in two minutes.")
        program = _clean(sent.get("name"))
        ask = {"ticket": secrets.token_urlsafe(32), "code": "".join(secrets.choice(CODE_LETTERS) for _ in range(4)),
               "name": program or _browser_name(request.headers.get("User-Agent", "")), "program": bool(program),
               "address": address, "at": time.monotonic(), "polled": time.monotonic(), "state": "waiting"}
        self._asking[secrets.token_hex(8)] = ask
        logger.info(f"🚪 {ask['name']} ({address}) asks to be let in: \"Lola\" → Camera → Devices in Home Assistant")
        return web.json_response({"ticket": ask["ticket"], "code": ask["code"], "seconds": ASK_S})

    async def _wait_route(self, request: web.Request) -> web.Response:
        """POST /door/wait {ticket}: has Espen answered yet? When he's let it in, it gets its key (once):
        a browser as a cookie, a program in the reply."""
        sent = await self._sent(request)
        self._forget_old()
        ticket = str(sent.get("ticket") or "")
        found = next(((i, a) for i, a in self._asking.items()
                      if secrets.compare_digest(a["ticket"].encode(), ticket.encode())), None)
        if found is None:
            return web.json_response({"state": "gone"})
        ask_id, ask = found
        ask["polled"] = time.monotonic()
        if not ask["program"] and self._device(request.cookies.get(COOKIE, "")):
            del self._asking[ask_id]        # (let in from another tab meanwhile)
            return web.json_response({"state": "in"})
        if ask["state"] == "waiting":
            return web.json_response({"state": "waiting"})
        del self._asking[ask_id]
        if ask["state"] == "refused":
            return web.json_response({"state": "refused"})
        key, now = secrets.token_urlsafe(32), int(time.time())
        self._devices[ask_id] = {"name": ask["name"], "program": ask["program"], "hash": _hash(key),
                                 "address": ask["address"], "added": now, "seen": now}
        self._save()
        if ask["program"]:
            return web.json_response({"state": "in", "key": key}, headers={"Cache-Control": "no-store"})
        response = web.json_response({"state": "in"})
        self._give_cookie(response, key)
        return response

    @staticmethod
    async def _sent(request: web.Request) -> dict:
        if ASK_HEADER not in request.headers:   # (what keeps other web pages from asking in his browser)
            raise web.HTTPForbidden(text=f"Needs the {ASK_HEADER} header.")
        if (request.content_length or 0) > 2000:
            raise web.HTTPRequestEntityTooLarge(max_size=2000, actual_size=request.content_length or 0)
        try:
            sent = await request.json()
        except ValueError:
            sent = {}
        return sent if isinstance(sent, dict) else {}

    def _forget_old(self) -> None:
        now = time.monotonic()
        for ask_id in [i for i, a in self._asking.items() if now - a["at"] > ASK_S or now - a["polled"] > WAITING_S]:
            del self._asking[ask_id]

    # ---------- Espen's side ("Lola" → Camera in Home Assistant, cameras.py) ----------

    def status(self) -> dict:
        self._forget_old()
        return {"locked": self.locked,
                "asking": [{"id": i, "name": a["name"], "code": a["code"], "address": a["address"]}
                           for i, a in self._asking.items() if a["state"] == "waiting"],
                "devices": sorted(({"id": i, **{k: d.get(k) for k in ("name", "program", "address", "added", "seen")}}
                                   for i, d in self._devices.items()), key=lambda d: -(d["seen"] or 0)),
                "voice": sorted(set(self._voice.values()))}

    def answer(self, ask_id: str, let_in: bool) -> bool:
        ask = self._asking.get(ask_id)
        if ask is None or ask["state"] != "waiting":
            return False
        ask["state"] = "in" if let_in else "refused"
        logger.info(f"🚪 {ask['name']} ({ask['address']}) was {'let in' if let_in else 'refused'}")
        return True

    def remove(self, device_id: str) -> bool:
        device = self._devices.pop(device_id, None)
        if device is None:
            return False
        self._save()
        logger.info(f"🚪 {device['name']} was removed: it has to ask again")
        if self.on_removed:
            asyncio.create_task(self.on_removed())
        return True

    # ---------- the voice link ----------

    async def voice_allowed(self, address: str) -> bool:
        """May the device at this address use the voice link?"""
        if not self.locked:
            return True
        mac = _mac_of(address)
        if mac and mac not in self._voice:
            await self._ask_home_assistant()
        if mac and mac in self._voice:
            return True
        self._log_refused(address, "tried the voice link")
        return False

    async def introduce_voice(self) -> None:
        """At start: find out which device may use the voice link, and say so in the log."""
        if not self.locked:
            logger.warning("🚪 the lock is off (option lola_door_lock): anything on the network can use her page and voice link")
            return
        await self._ask_home_assistant()
        if not self._voice:
            logger.warning("🚪 no voice device found in Home Assistant yet, so the voice link refuses everyone for now")
            return
        here = {mac: address for address, mac in _arp().items()}
        logger.info("🚪 locked. The voice link answers only: "
                    + ", ".join(f"{name} ({here.get(mac, 'not seen on the network yet')})" for mac, name in self._voice.items())
                    + f". {len(self._devices)} device(s) may use the page.")

    async def _ask_home_assistant(self) -> None:
        """The voice devices Home Assistant knows (kept when it can't be asked)."""
        if time.monotonic() - self._voice_asked_at < VOICE_ASK_S:
            return
        self._voice_asked_at = time.monotonic()
        try:
            found = voice_devices(await _device_registry())
        except Exception as e:
            logger.warning(f"🚪 couldn't ask Home Assistant for the voice devices: {e!r}")
            return
        if found and found != self._voice:
            self._voice = found
            self._save()

    def _log_refused(self, address: str, what: str) -> None:
        now = time.monotonic()
        if now - self._logged.get(address, -REFUSED_LOG_S) < REFUSED_LOG_S:
            return
        if len(self._logged) > 200:
            self._logged.clear()
        self._logged[address] = now
        logger.warning(f"🚪 refused {address}: it {what}, but hasn't been let in")


def voice_devices(registry: list[dict]) -> dict[str, str]:
    """MAC → name of the voice devices in Home Assistant's device registry."""
    found = {}
    for device in registry:
        described = " ".join(str(device.get(k) or "") for k in ("model", "name", "name_by_user"))
        if not re.search(r"\bvoice\b|voice-pe|voice_pe", described, re.I):
            continue
        for kind, value in (c for c in device.get("connections") or [] if len(c) == 2):
            if kind == "mac":
                found[value.lower()] = device.get("name_by_user") or device.get("name") or "voice device"
    return found


async def _device_registry() -> list[dict]:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("no SUPERVISOR_TOKEN")
    url = os.environ.get("HA_WEBSOCKET", "ws://supervisor/core/websocket")   # (tests give their own)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
        async with http.ws_connect(url, max_msg_size=32 * 1024 * 1024) as ws:
            async with asyncio.timeout(10):
                await ws.receive_json()   # auth_required
                await ws.send_json({"type": "auth", "access_token": token})
                if (await ws.receive_json()).get("type") != "auth_ok":
                    raise RuntimeError("Home Assistant refused the add-on")
                await ws.send_json({"id": 1, "type": "config/device_registry/list"})
                reply = await ws.receive_json()
    if not reply.get("success"):
        raise RuntimeError("Home Assistant didn't give its devices")
    return reply["result"]


def _arp() -> dict[str, str]:
    """Address → MAC, for the devices this machine has talked to lately."""
    try:
        rows = [line.split() for line in ARP_FILE.read_text().splitlines()[1:]]
    except OSError as e:
        logger.warning(f"🚪 can't tell the devices on the network apart: {e!r}")
        return {}
    return {row[0]: row[3].lower() for row in rows if len(row) >= 4 and row[3] != "00:00:00:00:00:00"}


def _mac_of(address: str) -> str | None:
    return _arp().get(address.removeprefix("::ffff:"))


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()


def _clean(name) -> str:
    return re.sub(r"[^\w .,'()-]", "", name).strip()[:40] if isinstance(name, str) else ""


def _browser_name(agent: str) -> str:
    """"Chrome on Windows", from a browser's User-Agent."""
    browser = next((name for sign, name in (("Home Assistant", "Home Assistant app"), ("Edg/", "Edge"), ("OPR/", "Opera"),
                                            ("Firefox/", "Firefox"), ("FxiOS", "Firefox"), ("CriOS", "Chrome"),
                                            ("SamsungBrowser", "Samsung browser"), ("Chrome/", "Chrome"),
                                            ("Safari/", "Safari")) if sign in agent), "A browser")
    system = next((name for sign, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android TV", "a TV"), ("GoogleTV", "a TV"),
                                           ("Tizen", "a TV"), ("Web0S", "a TV"), ("CrKey", "a Chromecast"),
                                           ("Android", "Android"), ("Windows", "Windows"), ("Mac OS X", "Mac"),
                                           ("Linux", "Linux")) if sign in agent), "")
    return f"{browser} on {system}" if system else browser


DOOR = Door()
