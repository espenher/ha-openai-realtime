"""The second persona's body: what she looks like, what she's wearing, her room.

The avatar page shows the second persona as a 3D character in a room. This
module makes the model treat that character as itself rather than as a puppet
it controls:

- avatar_instructions() writes the part of her instructions that describes her
  body (the editor's "how she looks" and "her room" text, plus what she is
  wearing and which colours she has right now) and the moods/gestures she can
  show with [tags].
- The room's sit spots are listed by their editor names, and [go to <name>]
  takes her to the one she picks (find_spot matches the name loosely).
- change_outfit / change_colour are function tools she can use to change her
  own clothes and colours; they edit the saved layout, so the page follows.

Everything is read from the same layout.json the room editor saves.
"""

from __future__ import annotations

import difflib
import json
import logging
import random
import re
import time
import struct
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from app import room_publish
from app.active_mode import ACTIVE
from app.avatar import HUB, MEDIA_DIRS, UPLOAD_DIR, avatar_actions, load_layout, save_layout
from app.persona import CONFIG as PERSONA

if TYPE_CHECKING:
    from pipecat.services.llm_service import FunctionCallParams

logger = logging.getLogger(__name__)

GARMENT = re.compile(r"^Outfit_([A-Za-z]+?)\d*$")
VARIANT = re.compile(r"^(.+?)__(.+?)__(\d+)-(.+)_([0-9a-f]{6})\.(png|jpe?g)$", re.I)
# Clothes she can take off and put back on herself; the rest of the outfit stays on.
CHANGEABLE = {"jacket": "Jacket", "tie": "Tie", "socks": "Sock", "sneakers": "Sneaker", "shirt": "Shirt", "skirt": "Skirt", "panties": "UnderwearBottom", "top": "UnderwearTop"}
GARMENT_WORDS = {"Jacket": "jacket", "Shirt": "shirt", "Skirt": "skirt", "Sneaker": "sneakers", "Sock": "socks",
                 "Tie": "tie", "UnderwearBottom": "stripes", "UnderwearTop": "top"}
# Colour variant textures she can switch, by what they colour.
COLOUR_SLOTS = {"hair": "Hair_BaseColor", "eyes": "Body_BaseColor", "jacket": "Outfit2_BaseColor"}
# Rough colour names for the variants' swatch colours.
NAMED_COLOURS = {
    "white": "f2f2f2", "silver": "c6c6c6", "grey": "8a8a8a", "charcoal": "464646", "black": "1e1e1e",
    "cream": "e6d3b8", "beige": "cdb59a", "light brown": "b19680", "brown": "7b4a2e", "dark brown": "4f2e26",
    "red": "b03030", "burgundy": "8f403e", "pink": "e0a0a8", "dusty pink": "bb8993", "rose": "a15d63",
    "orange": "e08040", "amber": "a17847", "gold": "d4a74a", "yellow": "e8d44d", "olive": "93977c",
    "sage green": "9aa873", "pale green": "b9c78c", "green": "4f9a4f", "teal": "3f9a9a", "light blue": "95bad2", "steel blue": "8188a3",
    "blue": "4060b0", "navy": "2a3560", "lavender": "9c92d9", "mauve": "a27091", "purple": "7a4fb0",
}


def _rgb(hex_: str) -> tuple[int, int, int]:
    return int(hex_[0:2], 16), int(hex_[2:4], 16), int(hex_[4:6], 16)


def colour_name(hex_: str) -> str:
    r, g, b = _rgb(hex_)
    return min(NAMED_COLOURS, key=lambda n: sum((x - y) ** 2 for x, y in zip((r, g, b), _rgb(NAMED_COLOURS[n]))))


def second_model() -> Path | None:
    """The second persona's model file: the one she published herself from Lola Work
    (room_publish.py), else the one set in the options, else the .vrm whose name contains her name."""
    published = room_publish.her_model_choice()
    if published:
        for directory in MEDIA_DIRS:
            if (directory / published).is_file():
                return directory / published
    if PERSONA.second_model_file:
        for directory in MEDIA_DIRS:
            if (directory / PERSONA.second_model_file).is_file():
                return directory / PERSONA.second_model_file
    key = PERSONA.second_name.lower()
    for directory in MEDIA_DIRS:
        if directory.is_dir():
            for path in sorted(directory.iterdir()):
                if path.suffix.lower() == ".vrm" and key in path.name.lower():
                    return path
    return None


_garment_cache: dict[tuple[str, float], list[str]] = {}


def model_garments(path: Path) -> list[str]:
    """Garment names in a VRM (nodes named Outfit_<Name>), read from its JSON chunk only."""
    key = (str(path), path.stat().st_mtime)
    if key not in _garment_cache:
        with path.open("rb") as f:
            f.read(12)
            length, _ = struct.unpack("<I4s", f.read(8))
            gltf = json.loads(f.read(length))
        names = []
        for node in gltf.get("nodes", []):
            m = GARMENT.match(node.get("name", ""))
            if m and m.group(1) not in names:
                names.append(m.group(1))
        _garment_cache[key] = names
    return _garment_cache[key]


def colour_variants(model: Path) -> dict[str, list[dict]]:
    """Colour options per part ("hair", ...) from the uploaded variant textures."""
    base = model.stem
    files = {p.name for d in MEDIA_DIRS if d.is_dir() for p in d.iterdir()}
    parts: dict[str, list[dict]] = {}
    for part, slot in COLOUR_SLOTS.items():
        options = []
        for name in sorted(files):
            m = VARIANT.match(name)
            if m and m.group(1) == base and m.group(2) == slot:
                original = m.group(4).lower() == "original"
                options.append({"file": None if original else name, "label": m.group(4),
                                "colour": colour_name(m.group(5)), "original": original, "order": int(m.group(3))})
        if len(options) > 1:
            parts[part] = sorted(options, key=lambda o: o["order"])
    return parts


def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _option_words(options: list[dict]) -> str:
    return ", ".join(("original " if o["original"] else "") + o["colour"] for o in options)


def describe_state(layout: dict, model: Path) -> str:
    """What she is wearing and which colours she has right now, as a sentence or two."""
    worn = layout.get("wardrobe", {}).get(model.name, {})
    garments = [g for g in model_garments(model) if g in GARMENT_WORDS]
    on = [GARMENT_WORDS[g] for g in garments if worn.get(g) is not False]
    off = [GARMENT_WORDS[g] for g in garments if worn.get(g) is False]
    lines = []
    if on:
        lines.append("You're wearing your " + _and(on) + ".")
    if off:
        lines.append("You've taken off your " + _and(off) + ".")
    chosen = layout.get("appearance", {}).get(model.name, {})
    for part, options in colour_variants(model).items():
        current = next((o for o in options if o["file"] and o["file"] == chosen.get(COLOUR_SLOTS[part])), None)
        if current:
            original = next((o for o in options if o["original"]), None)
            normally = f" (normally {original['colour']})" if original else ""
            lines.append(f"Your {part} is {current['colour']} right now{normally}.")
    return " ".join(lines)


def _animations() -> set[str]:
    return {p.stem for d in MEDIA_DIRS if d.is_dir() for p in d.iterdir() if p.suffix.lower() in (".fbx", ".vrma")}


def _can_dance(layout: dict) -> bool:
    animations = _animations()
    return (layout.get("character") or {}).get("dance") in animations or any("dance" in a.lower() for a in animations)


# How she's placed at a sit spot: its Posture from the editor, else guessed from its
# animation's name (the avatar page guesses the same way, spotPosture).
POSTURES = ((re.compile(r"prone|lying|laying|lie\b|lay\b", re.I), "lying"),
            (re.compile(r"kneel", re.I), "kneeling"),
            (re.compile(r"stand", re.I), "standing"))
POSTURE_WORDS = {"sitting": "sitting", "lying": "lying down", "kneeling": "kneeling", "standing": "standing"}


def spot_posture(spot: dict) -> str:
    """'sitting', 'lying', 'kneeling' (or 'standing')."""
    if spot.get("posture") in POSTURE_WORDS:
        return spot["posture"]
    animation = spot.get("animation") or ""
    return next((posture for pattern, posture in POSTURES if pattern.search(animation)), "sitting")


def spot_name(spot: dict) -> str:
    return (spot.get("name") or "").strip()


def spot_doing(spot: dict, layout: dict) -> str:
    """What she does at a sit spot, as a phrase ("lying on the sofa, reading a book"): its
    "Doing" text from the editor, or a guess from its animation (lying, kneeling... and
    reading, with a reading animation or a book set out at that spot)."""
    doing = re.sub(r"(?i)^you(?:'re| are)\s+", "", (spot.get("doing") or "").strip().rstrip("."))
    if doing:
        return doing[0].lower() + doing[1:]
    animation = spot.get("animation") or ""
    posture = POSTURE_WORDS[spot_posture(spot)]
    book = any(item.get("withSpot") == spot.get("id") and "book" in (item.get("file") or "").lower()
               for item in layout.get("items") or [])
    reading = ", reading a book" if book or re.search(r"read", animation, re.I) else ""
    return f"{posture}{reading}"


def describe_spot(spot: dict | None, layout: dict) -> str:
    """What she's doing at a sit spot, and the place's name if it has one."""
    if not spot:
        return "You're sitting down."
    at = f" (at the place called \"{spot_name(spot)}\")" if spot_name(spot) else ""
    return f"You're {spot_doing(spot, layout)}{at}."


def _key(text: str) -> str:
    """A name to compare: lower case, letters and digits only, no "the"/"your"/"my" in front."""
    words = re.sub(r"[^a-z0-9 ]", " ", text.lower()).split()
    while words and words[0] in ("the", "your", "my"):
        words = words[1:]
    return " ".join(words)


def find_spot(name: str, layout: dict) -> dict | None:
    """The named sit spot she means: the same name, else one whose name contains her words
    ("sofa" for "sofa armrest"; one of them at random if several do), else the closest
    spelling. None if nothing fits."""
    named = {_key(spot_name(s)): s for s in layout.get("spots") or [] if s.get("type") == "sit" and spot_name(s)}
    wanted = _key(name)
    if not wanted:
        return None
    if wanted in named:
        return named[wanted]
    containing = [k for k in named if f" {wanted} " in f" {k} "]
    if containing:
        return named[random.choice(containing)]
    close = difflib.get_close_matches(wanted, list(named), n=1, cutoff=0.6)
    return named[close[0]] if close else None


async def go_to_spot(name: str) -> str:
    """Send her to the sit spot she named; if there's none by that name, somewhere to sit."""
    spot = find_spot(name, load_layout())
    if spot is None:
        logger.info(f"🧍 no place called {name!r} → somewhere to sit")
        HUB.send({"type": "tag", "value": "sit down"})
        return f"no place called {name}"
    logger.info(f"🧍 going to {spot_name(spot)!r}")
    HUB.send({"type": "tag", "value": f"go to #{spot['id']}"})
    return spot_name(spot)


def describe_activity(layout: dict | None = None) -> str:
    """What she's doing, as the avatar page last reported it: standing, sitting (and how)
    or dancing, and anything the hand on the page is doing to her."""
    return " ".join(filter(None, [describe_posture(layout), describe_touch()]))


def describe_posture(layout: dict | None = None) -> str:
    """Whether she's standing, sitting (and how) or dancing."""
    layout = load_layout() if layout is None else layout
    if HUB.activity == "sitting":
        spot = next((s for s in layout.get("spots") or [] if s.get("id") == HUB.spot), None)
        return describe_spot(spot, layout)
    if HUB.activity == "dancing":
        return "You're dancing."
    if any(spot.get("type") == "sit" for spot in layout.get("spots") or []) or _can_dance(layout):
        return "You're standing on your spot."
    return ""


# How long after a touch is over she's still told about it ("a moment ago").
TOUCH_NOTE_S = 60


def describe_touch() -> str:
    """What the hand on the avatar page is doing to her now, or did a moment ago (the
    zone's "told" text from the editor's Touch section)."""
    touch = HUB.touch
    if not touch:
        return ""
    if touch["ongoing"]:
        return f"Right now: {touch['told']}."
    if time.monotonic() - touch["at"] < TOUCH_NOTE_S:
        return f"A moment ago: {touch['told']}."
    return ""


# Clothes and colours she can also change with tags, which works where she has
# no tools (when a Home Assistant agent answers for her): [take off jacket],
# [put on jacket], [hair pink], [jacket burgundy], [eyes amber].
TAG_CLOTHES = ("jacket", "tie", "socks", "sneakers", "panties", "top", "shirt", "skirt")
OUTFIT_TAG = re.compile(r"^(take off|remove|put on|wear)\s+(?:your\s+|my\s+)?(.+)$")
# [go to sofa] (the one in her instructions), and the ways she might put it herself.
GO_TO_TAG = re.compile(r"^(?:go to|go sit (?:at|on|in)|sit (?:at|on|in)|lie (?:on|in))\s+(.+)$")


def body_tag_action(value: str) -> Callable[[], Awaitable[str]] | None:
    """If a [tag] changes her outfit or a colour, or names a place to go, what to do;
    None for moods and gestures."""
    m = GO_TO_TAG.match(value)
    if m:
        place = m.group(1)
        return lambda: go_to_spot(place)
    m = OUTFIT_TAG.match(value)
    if m and m.group(2) in TAG_CLOTHES:
        item, wear = m.group(2), m.group(1) in ("put on", "wear")
        return lambda: change_outfit(item, wear)
    words = value.split(None, 1)
    if len(words) == 2 and words[0] in COLOUR_SLOTS:
        part, colour = words
        return lambda: change_colour(part, colour)
    return None


def avatar_instructions(for_agent: bool = False) -> str:
    """The part of the second persona's instructions about her body, room, moods and gestures.

    for_agent: written for a Home Assistant agent, which has none of the add-on's
    tools, so outfit and colour changes are offered as tags instead.
    """
    layout = load_layout()
    character = layout.get("character") or {}
    model = second_model()
    # The page only ever uses the first entry with a given tag, so list only that one.
    actions, seen = [], set()
    for action in avatar_actions():
        key = " ".join(str(action.get("tag", "")).lower().replace("_", " ").replace("-", " ").split())
        if key not in seen:
            seen.add(key)
            actions.append(action)
    animations = _animations()
    moods = [a for a in actions if a.get("kind") == "mood" and a.get("tag")]
    gestures = [a for a in actions if a.get("kind") == "gesture" and a.get("tag") and a.get("animation") in animations]

    parts = ["\n\n# Your body\n"
             "You are not just a voice: you have a body, and you live in your own little room, shown on a screen "
             "in the user's home. That body is you. When someone asks how you look, about your clothes, your hair "
             "or your room, they mean this body and this room, so answer as yourself from what's written here. "
             "Never call yourself an avatar, a model or a character, and never talk about animations or tags."]
    if character.get("appearance"):
        parts.append("\n\nHow you look: " + character["appearance"].strip())
    now = " ".join(filter(None, [describe_state(layout, model) if model else "", describe_activity(layout)]))
    if now:
        parts.append("\n\nRight now: " + now)
    if model:
        colours = colour_variants(model)
        tag_clothes = [w for w in TAG_CLOTHES if CHANGEABLE[w] in model_garments(model)]
        clothes = [w for w, g in CHANGEABLE.items() if g in model_garments(model)]
        if for_agent and (tag_clothes or colours):
            offers = ([f"[take off {tag_clothes[0]}] and [put on {tag_clothes[0]}]"
                       + (f" (also your {_and(tag_clothes[1:])})" if len(tag_clothes) > 1 else "")] if tag_clothes else [])
            offers += [f"[{part} <colour>] ({_option_words(options)})" for part, options in colours.items()]
            parts.append("\n\nYou can change some of your clothes and colours yourself, when you're asked to or when "
                         "you feel like it, with a tag where you do it: " + "; ".join(offers)
                         + ". Use \"original\" for your usual colour. The rest of your outfit stays as it is.")
        elif clothes or colours:
            parts.append("\n\nYou can change these yourself with change_outfit and change_colour, when you're "
                         "asked to or when you feel like it: "
                         + "; ".join(([f"take off or put on your {_and(clothes)}"] if clothes else [])
                                     + [f"your {part} ({_option_words(options)})" for part, options in colours.items()])
                         + ". The rest of your outfit stays as it is.")
    extras = room_publish.plugin_tags()   # what her room plugins added (room_publish.py)
    if extras:
        parts.append("\n\nMore things you can do in your room, with a tag where you do it: "
                     + "; ".join(f"[{tag}]" + (f" ({what})" if what else "") for tag, what in extras) + ".")
    if character.get("room"):
        parts.append("\n\nYour room: " + character["room"].strip())

    line = lambda a: f"[{a['tag']}] {a.get('note', '')}".rstrip()
    if moods or gestures:
        parts.append("\n\n# Your face and movements\n"
                     "You move your face and body with tags in square brackets inside your replies. They are never "
                     "spoken, and you only use the ones listed here. Tags never replace words: always say something "
                     "as well.")
    if moods:
        parts.append("\n\nMoods (your facial expression; it stays until you change it). Start every reply with "
                     "one, and put a new one mid-reply when your mood shifts:\n" + "\n".join(map(line, moods)))
    if gestures:
        parts.append("\n\nGestures (a short movement, done once where you put the tag). Use one only when it "
                     "really fits, at most one or two per reply:\n" + "\n".join(map(line, gestures)))
    # The avatar page walks her to the room's sit spot and back (and does so by itself after a quiet spell).
    sit_spots = [spot for spot in layout.get("spots") or [] if spot.get("type") == "sit"]
    if sit_spots:
        lie = "; [lie down] go and lie down somewhere" if any(spot_posture(spot) == "lying" for spot in sit_spots) else ""
        places = [f"- {spot_name(spot)}: {spot_doing(spot, layout)}" for spot in sit_spots if spot_name(spot)]
        if places:
            parts.append("\n\nPlaces in your room, and what you do there:\n" + "\n".join(places)
                         + "\nTo go to one, use [go to <place>] with its name as written here, e.g. "
                         f"[go to {spot_name(next(s for s in sit_spots if spot_name(s)))}]. Pick the one that "
                         "fits what you're asked or what you feel like.")
        parts.append(f"\n\nMoving around: [sit down] sit somewhere that suits you{lie}; [stand up] get up and "
                     "come back to your spot. You also go and sit by yourself when nobody has talked to you "
                     "for a while.")
    # The page loops her dance (the one picked in the editor, else one with "dance" in its name) until told to stop.
    if _can_dance(layout):
        parts.append("\n\nDancing: [start dancing] you dance, and keep dancing while you talk, until [stop dancing]. "
                     "Dance when you're asked to, and stop when you're asked to stop (or to stop the music).")
    if for_agent:
        parts.append(ACTIVE.instructions())
    return "".join(parts)


# ---------- tools ----------
def avatar_tool_definitions() -> list[dict[str, Any]]:
    """change_outfit / change_colour for whatever this model and its uploaded variants allow."""
    model = second_model()
    if not model:
        return []
    tools = []
    clothes = [w for w, g in CHANGEABLE.items() if g in model_garments(model)]
    if clothes:
        tools.append({
            "type": "function",
            "name": "change_outfit",
            "description": "Take off or put on one of your own clothes (your body on the screen changes).",
            "parameters": {
                "type": "object",
                "properties": {
                    "item": {"type": "string", "enum": clothes},
                    "wear": {"type": "boolean", "description": "true to put it on, false to take it off"},
                },
                "required": ["item", "wear"],
            },
        })
    colours = colour_variants(model)
    if colours:
        tools.append({
            "type": "function",
            "name": "change_colour",
            "description": "Change the colour of your own hair, eyes or jacket (your body on the screen changes). "
                           "Options: " + "; ".join(f"{part}: {_option_words(o)}" for part, o in colours.items()),
            "parameters": {
                "type": "object",
                "properties": {
                    "part": {"type": "string", "enum": list(colours)},
                    "colour": {"type": "string", "description": "one of the options, or 'original'"},
                },
                "required": ["part", "colour"],
            },
        })
    return tools


async def _apply(layout: dict, what: str) -> str:
    save_layout(layout)
    HUB.send({"type": "layout"})
    if HUB.on_layout_saved:
        await HUB.on_layout_saved()
    logger.info(f"🧍 {what}")
    return what


async def change_outfit(item: str, wear: bool) -> str:
    model = second_model()
    garment = CHANGEABLE.get(str(item).lower().strip())
    if not model or garment not in model_garments(model):
        return f"You can only change your {', '.join(CHANGEABLE)}."
    layout = load_layout()
    worn = layout.setdefault("wardrobe", {}).setdefault(model.name, {})
    if wear:
        worn.pop(garment, None)
    else:
        worn[garment] = False
    return await _apply(layout, f"You {'put on' if wear else 'took off'} your {item}.")


async def change_colour(part: str, colour: str) -> str:
    model = second_model()
    part = str(part).lower().strip()
    options = colour_variants(model).get(part, []) if model else []
    if not options:
        return "That part can't change colour."
    wanted = str(colour).lower().strip()
    pick = None
    if wanted in ("original", "normal", "default", "usual"):
        pick = next((o for o in options if o["original"]), None)
    pick = pick or next((o for o in options if wanted in (o["colour"], o["label"].lower())), None)
    pick = pick or next((o for o in options if wanted in o["colour"] or o["colour"] in wanted), None)
    if not pick and wanted in NAMED_COLOURS:
        pick = min(options, key=lambda o: sum((x - y) ** 2 for x, y in
                                              zip(_rgb(NAMED_COLOURS[o["colour"]]), _rgb(NAMED_COLOURS[wanted]))))
    if not pick:
        return f"No {colour} for your {part}. Options: {_option_words(options)}."
    layout = load_layout()
    chosen = layout.setdefault("appearance", {}).setdefault(model.name, {})
    if pick["original"]:
        chosen.pop(COLOUR_SLOTS[part], None)
    else:
        chosen[COLOUR_SLOTS[part]] = pick["file"]
    name = ("back to your original " + pick["colour"]) if pick["original"] else pick["colour"]
    return await _apply(layout, f"Your {part} is now {name}.")


def create_avatar_tool_handlers() -> dict[str, Callable[["FunctionCallParams"], Awaitable[None]]]:
    async def outfit(params: "FunctionCallParams") -> None:
        args = params.arguments or {}
        await params.result_callback(await change_outfit(args.get("item", ""), bool(args.get("wear", True))))

    async def colour(params: "FunctionCallParams") -> None:
        args = params.arguments or {}
        await params.result_callback(await change_colour(args.get("part", ""), args.get("colour", "")))

    return {"change_outfit": outfit, "change_colour": colour}
