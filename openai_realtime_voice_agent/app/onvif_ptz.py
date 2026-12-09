"""Talking ONVIF to the room camera ourselves, for turning it (eyes.py).

Home Assistant's onvif.ptz service can only send moves: it can't say where the camera
points, its continuous moves last at most a second, and an absolute move takes one distance
for both directions. The camera itself answers all of that, so her eyes ask it directly:
where it points (GetStatus), go to a place (AbsoluteMove), move by some (RelativeMove),
move until stopped (ContinuousMove, Stop).

The login is the one in the camera's stream address (lola_eyes_rtsp); the camera's ONVIF
port is ONVIF_PORT (a Tapo's is 2020). Requests are signed the ONVIF way (WS-Security
UsernameToken with a password digest), with the camera's own clock. Nothing here logs the
password. Positions are ONVIF's: x and y from -1 to 1 across the camera's range.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import logging
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlsplit

import aiohttp

logger = logging.getLogger(__name__)

ONVIF_PORT = int(os.environ.get("LOLA_EYES_ONVIF_PORT", "2020") or 2020)
TIMEOUT_S = 8

_ENVELOPE = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
<s:Header>{security}</s:Header>
<s:Body>{body}</s:Body>
</s:Envelope>"""
_SECURITY = (
    '<Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
    "<UsernameToken><Username>{user}</Username>"
    '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</Password>'
    '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{nonce}</Nonce>'
    '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{created}</Created>'
    "</UsernameToken></Security>")
DEVICE = "http://www.onvif.org/ver10/device/wsdl"
MEDIA = "http://www.onvif.org/ver10/media/wsdl"
PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
SCHEMA = "http://www.onvif.org/ver10/schema"


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(root: ET.Element, *names: str) -> ET.Element | None:
    """The first element along this path of local names (any depth for the first)."""
    for start in root.iter():
        if _local(start.tag) != names[0]:
            continue
        node: ET.Element | None = start
        for name in names[1:]:
            node = next((c for c in node if _local(c.tag) == name), None)
            if node is None:
                break
        if node is not None:
            return node
    return None


class OnvifError(Exception):
    pass


class Camera:
    """One camera's PTZ, from its stream address (rtsp://user:password@host:554/...)."""

    def __init__(self, rtsp: str) -> None:
        parts = urlsplit(rtsp)
        self.host = parts.hostname or ""
        self.user = unquote(parts.username or "")
        self._password = unquote(parts.password or "")
        self.device_url = f"http://{self.host}:{ONVIF_PORT}/onvif/device_service"
        self.ptz_url = self.media_url = ""
        self.profile = ""
        self._offset = 0.0          # the camera's clock minus ours, seconds
        self.ready = False
        self.problem = ""

    @property
    def usable(self) -> bool:
        return bool(self.host and self.user)

    # ----- requests -----

    def _security(self) -> str:
        nonce = os.urandom(16)
        created = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=self._offset)
                   ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + self._password.encode()).digest()).decode()
        return _SECURITY.format(user=_esc(self.user), digest=digest, nonce=base64.b64encode(nonce).decode(), created=created)

    async def _call(self, url: str, body: str, signed: bool = True) -> ET.Element:
        envelope = _ENVELOPE.format(security=self._security() if signed else "", body=body)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as http:
                async with http.post(url, data=envelope.encode(),
                                     headers={"Content-Type": "application/soap+xml; charset=utf-8"}) as r:
                    text = await r.text()
        except Exception as e:
            raise OnvifError(f"the camera didn't answer ({e.__class__.__name__})") from None
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            raise OnvifError(f"the camera answered HTTP {r.status} with something that isn't ONVIF") from None
        fault = _find(root, "Fault")
        if fault is not None:
            reason = " ".join(t.strip() for t in fault.itertext() if t.strip())[:200]
            raise OnvifError(f"the camera said no: {reason}")
        return root

    # ----- setting up -----

    async def connect(self) -> bool:
        """Its clock, its services and the profile to turn. True when it can be turned."""
        if not self.usable:
            self.problem = "no camera login in the stream address"
            return False
        try:
            root = await self._call(self.device_url, f'<GetSystemDateAndTime xmlns="{DEVICE}"/>', signed=False)
            utc = _find(root, "UTCDateTime")
            if utc is not None:
                d, t = _find(utc, "Date"), _find(utc, "Time")
                num = lambda node, name: int(_find(node, name).text)   # noqa: E731
                theirs = datetime.datetime(num(d, "Year"), num(d, "Month"), num(d, "Day"), num(t, "Hour"),
                                           num(t, "Minute"), num(t, "Second"), tzinfo=datetime.timezone.utc)
                self._offset = (theirs - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
            root = await self._call(self.device_url, f'<GetCapabilities xmlns="{DEVICE}"><Category>All</Category></GetCapabilities>')
            for service in ("PTZ", "Media"):
                node = _find(root, "Capabilities", service, "XAddr")
                if node is None:
                    node = _find(root, service, "XAddr")
                if node is not None and node.text:
                    setattr(self, "ptz_url" if service == "PTZ" else "media_url", node.text.strip())
            if not self.ptz_url:
                self.problem = "the camera has no PTZ service"
                return False
            root = await self._call(self.media_url or self.device_url, f'<GetProfiles xmlns="{MEDIA}"/>')
            profiles = [p for p in root.iter() if _local(p.tag) == "Profiles"]
            with_ptz = [p for p in profiles if any(_local(c.tag) == "PTZConfiguration" for c in p)]
            chosen = (with_ptz or profiles or [None])[0]
            if chosen is None:
                self.problem = "the camera has no media profiles"
                return False
            self.profile = chosen.get("token", "")
            self.ready, self.problem = True, ""
            return True
        except OnvifError as e:
            self.problem = str(e)
            return False

    # ----- turning -----

    async def status(self) -> dict:
        """{"x", "y"} where it points (ONVIF's -1..1), and whether it's moving."""
        root = await self._call(self.ptz_url, f'<GetStatus xmlns="{PTZ}"><ProfileToken>{_esc(self.profile)}</ProfileToken></GetStatus>')
        pan_tilt = _find(root, "Position", "PanTilt")
        moving = _find(root, "MoveStatus", "PanTilt")
        out: dict = {"moving": (moving.text or "").strip().upper() == "MOVING" if moving is not None else None}
        if pan_tilt is not None:
            out["x"], out["y"] = float(pan_tilt.get("x", "nan")), float(pan_tilt.get("y", "nan"))
        return out

    def _pan_tilt(self, x: float, y: float) -> str:
        return f'<PanTilt xmlns="{SCHEMA}" x="{max(-1.0, min(1.0, x)):.4f}" y="{max(-1.0, min(1.0, y)):.4f}"/>'

    async def absolute(self, x: float, y: float) -> None:
        await self._call(self.ptz_url, f'<AbsoluteMove xmlns="{PTZ}"><ProfileToken>{_esc(self.profile)}</ProfileToken>'
                                       f"<Position>{self._pan_tilt(x, y)}</Position></AbsoluteMove>")

    async def relative(self, dx: float, dy: float) -> None:
        await self._call(self.ptz_url, f'<RelativeMove xmlns="{PTZ}"><ProfileToken>{_esc(self.profile)}</ProfileToken>'
                                       f"<Translation>{self._pan_tilt(dx, dy)}</Translation></RelativeMove>")

    async def continuous(self, vx: float, vy: float) -> None:
        await self._call(self.ptz_url, f'<ContinuousMove xmlns="{PTZ}"><ProfileToken>{_esc(self.profile)}</ProfileToken>'
                                       f"<Velocity>{self._pan_tilt(vx, vy)}</Velocity></ContinuousMove>")

    async def stop(self) -> None:
        await self._call(self.ptz_url, f'<Stop xmlns="{PTZ}"><ProfileToken>{_esc(self.profile)}</ProfileToken>'
                                       "<PanTilt>true</PanTilt><Zoom>false</Zoom></Stop>")

    def describe(self) -> dict:
        """What's known about it, without the login."""
        return {"host": self.host, "port": ONVIF_PORT, "ready": self.ready, "profile": self.profile,
                "ptz_service": bool(self.ptz_url), "clock_offset_s": round(self._offset, 1), "problem": self.problem}


def redact(text: str) -> str:
    return re.sub(r"(\w+://)[^/@\s]+@", r"\1…@", text)

