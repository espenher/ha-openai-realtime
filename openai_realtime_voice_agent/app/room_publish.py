"""Lola publishing to her own room from Lola Work: her model, and room plugins.

Her model
  PUT  /work/model/<name>.vrm   the file (body); the previous file of that name is kept
                                in .backup/, and her_model.json makes it her model
                                (avatar_body.second_model() checks it before the options)
  POST /work/model/undo         back to the previous file of that name, or her previous model
  GET  /work/model              {"model", "previous"}

Room plugins: small JavaScript modules the room page loads at startup (avatar.html,
"room plugins"), so her room's behaviour can change without changing the add-on.
Each is plugins/<name>.js plus plugins/<name>.json, a manifest:
  {"description": "...", "tags": [{"tag": "wings off", "description": "fold your wings away"}]}
whose tags go into her instructions (avatar_body.avatar_instructions).
  GET    /plugins                   [{"name", "version", "manifest"}]
  GET    /plugins/<name>.js         the module
  PUT    /work/plugins/<name>       {"code", "manifest"}; the previous version goes to .backup/
  POST   /work/plugins/<name>/undo  back to the previous version (or removed, if it was new)
  DELETE /work/plugins/<name>       removed (kept in .backup/)

Every change tells the room pages to reload. Contents are never logged; the add-on
doesn't look at what a plugin or model is, only that it's the right kind of file.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from aiohttp import web

logger = logging.getLogger(__name__)

MEDIA = Path(os.environ.get("AVATAR_MEDIA_DIR", "/media/avatar"))
PLUGINS = MEDIA / "plugins"
BACKUPS = MEDIA / ".backup"
CHOICE = MEDIA / "her_model.json"
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,80}\.vrm$")
MAX_PLUGIN_BYTES = 512 * 1024
MAX_MODEL_BYTES = 200 * 1024 * 1024
BACKUPS_KEPT = 3
TAG_TEXT = re.compile(r"^[A-Za-z][A-Za-z0-9 _'-]{0,59}$")   # what avatar.py's TAG accepts


# ---------- her model ----------

def her_model_choice() -> str | None:
    """The model file she published herself, if any (and it's still there)."""
    try:
        name = json.loads(CHOICE.read_text(encoding="utf-8")).get("model")
    except (OSError, ValueError):
        return None
    return name if name and (MEDIA / name).is_file() else None


async def put_model(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if not MODEL_NAME.match(name):
        raise web.HTTPBadRequest(text="model name: letters, digits, spaces, _ . - and .vrm")
    body = await request.read()
    if len(body) > MAX_MODEL_BYTES or body[:4] != b"glTF" or b"VRM" not in body[:2_000_000]:
        raise web.HTTPBadRequest(text="expected a VRM file (glTF binary with VRM data) under 200 MB")
    target = MEDIA / name
    backed_up = _backup(target)
    _write_atomic(target, body)
    previous = her_model_choice()
    choice = {"model": name, "previous": previous if previous and previous != name else _load_choice().get("previous"),
              "backup": backed_up.name if backed_up else None, "at": time.time()}
    _write_atomic(CHOICE, json.dumps(choice, indent=1).encode("utf-8"))
    logger.info(f"🛠️ Lola published her model ({len(body) / 1e6:.0f} MB)")
    _reload_rooms()
    return web.json_response({"ok": True, "model": name, "backup": bool(backed_up)})


async def undo_model(request: web.Request) -> web.Response:
    choice = _load_choice()
    name, backup = choice.get("model"), choice.get("backup")
    if name and backup and (BACKUPS / backup).is_file():
        shutil.copy2(BACKUPS / backup, MEDIA / name)
        choice["backup"] = None
        what = "the previous version of her model"
    elif choice.get("previous"):
        choice = {"model": choice["previous"], "previous": None, "backup": None, "at": time.time()}
        what = "her previous model"
    elif CHOICE.exists():   # (her first published model: back to the one the add-on's settings pick)
        CHOICE.unlink()
        logger.info("🛠️ Lola went back to the model set in the add-on")
        _reload_rooms()
        return web.json_response({"ok": True, "now": "the model set in the add-on", "model": None})
    else:
        raise web.HTTPConflict(text="nothing to go back to")
    _write_atomic(CHOICE, json.dumps(choice, indent=1).encode("utf-8"))
    logger.info(f"🛠️ Lola went back to {what}")
    _reload_rooms()
    return web.json_response({"ok": True, "now": what, "model": choice["model"]})


async def get_model(request: web.Request) -> web.Response:
    choice = _load_choice()
    return web.json_response({"model": her_model_choice(), "previous": choice.get("previous")})


def _load_choice() -> dict:
    try:
        data = json.loads(CHOICE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------- room plugins ----------

def plugin_tags() -> list[tuple[str, str]]:
    """(tag, what it does) from every plugin's manifest, for her instructions."""
    tags = []
    for manifest in (_manifest(p.stem) for p in sorted(PLUGINS.glob("*.js"))):
        for t in manifest.get("tags") or []:
            if isinstance(t, dict) and TAG_TEXT.match(str(t.get("tag", ""))):
                tags.append((str(t["tag"]).strip().lower(), str(t.get("description", "")).strip()[:200]))
    return tags


async def list_plugins(request: web.Request) -> web.Response:
    out = [{"name": p.stem, "version": int(p.stat().st_mtime * 1000), "manifest": _manifest(p.stem)}
           for p in sorted(PLUGINS.glob("*.js"))] if PLUGINS.is_dir() else []
    return web.json_response(out, headers={"Cache-Control": "no-cache"})


async def get_plugin(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    path = PLUGINS / f"{name}.js"
    if not NAME.match(name) or not path.is_file():
        raise web.HTTPNotFound()
    return web.Response(body=path.read_bytes(), content_type="text/javascript", headers={"Cache-Control": "no-cache"})


async def put_plugin(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if not NAME.match(name):
        raise web.HTTPBadRequest(text="plugin name: lower-case letters, digits, _ and -")
    try:
        sent = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="not JSON")
    code, manifest = sent.get("code") if isinstance(sent, dict) else None, (sent or {}).get("manifest") or {}
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > MAX_PLUGIN_BYTES:
        raise web.HTTPBadRequest(text="code: the module's text, under 512 kB")
    if not isinstance(manifest, dict):
        raise web.HTTPBadRequest(text="manifest must be an object")
    PLUGINS.mkdir(parents=True, exist_ok=True)
    backed_up = _backup(PLUGINS / f"{name}.js")
    _backup(PLUGINS / f"{name}.json")
    _write_atomic(PLUGINS / f"{name}.json", json.dumps(manifest, indent=1, ensure_ascii=False).encode("utf-8"))
    _write_atomic(PLUGINS / f"{name}.js", code.encode("utf-8"))
    logger.info(f"🛠️ Lola published a room plugin ({name})")
    _reload_rooms()
    return web.json_response({"ok": True, "replaced": bool(backed_up)})


async def undo_plugin(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if not NAME.match(name):
        raise web.HTTPBadRequest(text="bad name")
    restored = False
    for suffix in (".js", ".json"):
        latest = _latest_backup(f"plugins_{name}{suffix}")
        if latest:
            shutil.copy2(latest, PLUGINS / f"{name}{suffix}")
            latest.unlink()
            restored = True
        elif (PLUGINS / f"{name}{suffix}").exists():
            (PLUGINS / f"{name}{suffix}").unlink()   # (it was new: undo removes it)
    logger.info(f"🛠️ Lola undid her room plugin {name} ({'previous version back' if restored else 'removed'})")
    _reload_rooms()
    return web.json_response({"ok": True, "now": "previous version" if restored else "removed"})


async def delete_plugin(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if not NAME.match(name) or not (PLUGINS / f"{name}.js").exists():
        raise web.HTTPNotFound()
    for suffix in (".js", ".json"):
        path = PLUGINS / f"{name}{suffix}"
        if path.exists():
            _backup(path)
            path.unlink()
    logger.info(f"🛠️ Lola removed her room plugin {name}")
    _reload_rooms()
    return web.json_response({"ok": True})


def _manifest(name: str) -> dict:
    try:
        data = json.loads((PLUGINS / f"{name}.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------- shared ----------

def _backup(path: Path) -> Path | None:
    """Keep a copy of a file before it's replaced (the newest BACKUPS_KEPT per file)."""
    if not path.is_file():
        return None
    BACKUPS.mkdir(parents=True, exist_ok=True)
    key = (f"plugins_{path.name}" if path.parent == PLUGINS else path.name)
    copy = BACKUPS / f"{key}.{int(time.time() * 1000)}"
    shutil.copy2(path, copy)
    for old in sorted(BACKUPS.glob(f"{key}.*"))[:-BACKUPS_KEPT]:
        old.unlink()
    return copy


def _latest_backup(key: str) -> Path | None:
    found = sorted(BACKUPS.glob(f"{key}.*")) if BACKUPS.is_dir() else []
    return found[-1] if found else None


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    os.replace(part, path)


def _reload_rooms() -> None:
    try:
        from app.avatar import HUB   # (here: avatar.py imports this module)
        HUB.send({"type": "reload"})
    except Exception as e:
        logger.warning(f"🛠️ couldn't tell the room pages to reload: {e!r}")
