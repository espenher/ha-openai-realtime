"""Lola's direct brain: a trial next to her Home Assistant agent.

Normally her replies come from her Home Assistant conversation agent (ha_agent.py): the
add-on hands it text and Home Assistant calls Claude. This brain calls Claude itself,
with the same prompt, model settings and Home Assistant tools, so the two can be
compared. What it adds: she really sees. A look at Espen's screen puts the pictures
themselves in front of her, not another model's description of them.

It's a subclass of the agent, so the conversation logic is the same (the context in
front of each new conversation, the update lines, her chat log and diary); only
_send(), the part that gets an answer, differs.

Where things come from, read again whenever a conversation starts:
  - her prompt and model settings: her Home Assistant agent's own settings, read from
    Home Assistant's config folder (mapped read-only), so editing them in Home Assistant
    changes both brains. The prompt is never logged, only its length. Two add-on options
    can give this brain its own model and thinking effort (lola_brain_model,
    lola_brain_effort), so it can run a newer model while her agent, the fallback, stays
    on one Home Assistant's code knows.
  - her Home Assistant tools and their instructions: Home Assistant's MCP server, for the
    same LLM API(s) her agent uses (/api/mcp/<api>).
  - the API key: the add-on option lola_brain_api_key.

Used only while its switch (lola_brain_switch, default input_boolean.lola_direct_brain)
is on. If it fails before she has used a Home Assistant tool, her agent answers that
turn instead (Brains, below). Switched off, everything works exactly as before.

Pictures stay in her conversation for at least PICTURE_TURNS of her turns, then make way
for a note that she saw something there (each later turn sends the whole conversation
again, pictures included). Taking a picture out changes an earlier part of the
conversation, so old pictures go all together, every PICTURE_BATCH turns at most: after
such a change the prompt cache can't be reused from that point on, and the thinking she
did after it no longer fits (newer models refuse it), so that thinking is removed too.

She looks through cameras too (look_through_camera: Espen's phone, the room webcam; see
cameras.py), and a photo he sends her from his phone comes with the turn itself
(Brains.ask(images=...)). That replaces his look_at_camera script while this brain answers.

She can watch a film with him (watch_together; see watch_mode.py). While they watch, each
turn brings the film's newest notes, subtitles and pictures, her conversation stays open
longer, and its cache lasts an hour. When they stop, she writes her notes on the show
(quiet_request: in her conversation, never said aloud), and the same tool reads them later
(show_notes.py).

Her long-term memory (long_memory.py): she can search all her older memories with
think_back, and each night she sorts her notes into what she knows through ask_aside(), a
request outside her conversations made as her (her prompt and model).

With the room camera set up as her eyes (eyes.py), she has her eyes tool (look, zoom, turn,
look around, saved views; the room webcam then leaves look_through_camera), and in active
mode each of her turns comes with what's in front of her, or a line saying nothing has
changed. Her diary request never does.

He can write to her too (chat.py, kind "typed"): the same conversation and memories, but
her answer goes to the chat page. People write with longer breaks than they talk, so a
conversation he types in stays open, and cached, for about an hour after his last message.

Her replies are streamed: each piece of text goes to her voice as Claude writes it
(Brains.ask(on_text=...), spoken through ha_agent.StreamedReply), so she starts talking
at her first sentence, and what she says before using a tool ("let me look") is said
while the tool works. Once she has started speaking, a failure no longer hands the turn
to her agent (that would start the answer over).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import pathlib
import re
import time
import uuid
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import aiohttp

from app import long_memory, memory, show_notes
from app.cameras import CAMERA_NAMES, CAMERAS
from app.eyes import EYES, GLANCE_TOOL as EYES_GLANCE_TOOL, TOOL as EYES_TOOL, TOOL_NAME as EYES_TOOL_NAME
from app.eyes_drift import DriftTags
from app.ha_agent import HA_API, HAConversationAgent, _headers, _speech
from app.pc_link import PC_LINK, WHAT as LOOK_KINDS
from app.persona import CONFIG as PERSONA
from app.watch_mode import WATCH

logger = logging.getLogger(__name__)

STORAGE = pathlib.Path(os.environ.get("HA_STORAGE_DIR", "/homeassistant/.storage"))
MCP_BASE = os.environ.get("LOLA_BRAIN_MCP_BASE", "http://supervisor/core/api/mcp")
SWITCH = os.environ.get("LOLA_BRAIN_SWITCH") or "input_boolean.lola_direct_brain"
API_KEY_ENV = "LOLA_BRAIN_API_KEY"
BASE_URL_ENV = "LOLA_BRAIN_BASE_URL"   # only for tests against a stand-in API

MODEL_ENV = "LOLA_BRAIN_MODEL"     # add-on option lola_brain_model: this brain's model, if not her agent's
EFFORT_ENV = "LOLA_BRAIN_EFFORT"   # add-on option lola_brain_effort: its thinking effort, if not her agent's
BINDING_BETA = "thinking-binding-controls-2026-08-01"   # (thinking.block_binding)

MAX_ROUNDS = 10          # model calls in one turn, tool use in between (as Home Assistant's agent)
PICTURE_TURNS = 3        # her turns a look's pictures stay in the conversation at least ...
PICTURE_BATCH = 6        # ... before old ones go, all together, once the oldest has stayed this many more
REQUEST_TIMEOUT_S = 30   # an answer later than this is no use to a voice; her agent takes over
TYPED_IDLE_S = 55 * 60   # a conversation he types in stays open this long after his last message
                         # (just under the hour its cache lasts, so her diary request still uses it)
USER_NAME = "Supervisor"   # who Home Assistant sees asking (the add-on's token), for {{ user_name }}

# Home Assistant's own values for agent settings that were never changed
# (homeassistant/components/anthropic/const.py DEFAULT, 2026.9) and its prompt for an
# agent without one (helpers/llm.py DEFAULT_INSTRUCTIONS_PROMPT).
HA_DEFAULTS: dict[str, Any] = {
    "chat_model": "claude-haiku-4-5",
    "code_execution": False,
    "max_tokens": 3000,
    "prompt_caching": "prompt",
    "thinking_budget": 1024,
    "thinking_effort": "low",
    "tool_search": False,
    "web_fetch": False,
    "web_fetch_max_uses": 5,
    "web_search": False,
    "user_location": False,
    "web_search_max_uses": 5,
}
HA_DEFAULT_PROMPT = ("You are a voice assistant for Home Assistant.\n"
                     "Answer questions about the world truthfully.\n"
                     "Respond simply and to the point in plain text.\n")

LOOK_TOOL_NAME = "look_at_screen"   # replaces Home Assistant's script of that name
LOOK_TOOL = {
    "name": LOOK_TOOL_NAME,
    "description": (
        "Look at Espen's PC screen (his screen app, Lola PC, sends the pictures). You see the "
        "pictures yourself. what: 'screen' for his screen right now; 'just_happened' for the "
        "few seconds before he started talking (for \"did you see that?\"); 'pointer' for a "
        "close-up of what his mouse pointer is on (\"look at this\")."),
    "input_schema": {
        "type": "object",
        "properties": {"what": {"type": "string", "enum": list(LOOK_KINDS)}},
        "required": ["what"],
    },
}
CAMERA_TOOL_NAME = "look_through_camera"
OLD_CAMERA_SCRIPT = "look_at_camera"   # Home Assistant's script (the old phone app): this replaces it
CAMERA_TOOL = {
    "name": CAMERA_TOOL_NAME,
    "description": (
        "Look through a camera. You see the picture yourself. camera: 'phone' for Espen's phone "
        "(while he has your camera page open in the Home Assistant app, or a photo he just "
        "sent you): what he's holding up or pointing at when it isn't on his PC screen; 'webcam' "
        "for the room webcam (only while he has it switched on)."),
    "input_schema": {
        "type": "object",
        "properties": {"camera": {"type": "string", "enum": list(CAMERA_NAMES)}},
        "required": ["camera"],
    },
}
# With her eyes set up (eyes.py), the room camera is theirs: this one keeps his phone.
PHONE_TOOL = {
    "name": CAMERA_TOOL_NAME,
    "description": (
        "Look through Espen's phone camera. You see the picture yourself. It works while he has "
        "your camera page open in the Home Assistant app, or when he's just sent you a photo: "
        "for what he's holding up or pointing at when it isn't on his PC screen or in view of "
        "your eyes. (The room camera is your eyes tool.)"),
    "input_schema": {
        "type": "object",
        "properties": {"camera": {"type": "string", "enum": ["phone"]}},
    },
}
WATCH_TOOL_NAME = "watch_together"
WATCH_TOOL = {
    "name": WATCH_TOOL_NAME,
    "description": (
        "Start or stop watching a film or show together with Espen. While you watch, pictures "
        "from it come to you every so often, with short notes on what's been on screen and the "
        "subtitles, and you may get a turn to comment at good moments. where: 'tv' for the TV or "
        "'pc' for his PC screen; leave it out to use the last place. title: the film's or show's "
        "name, if you know it (also to set it while watching). episode: which episode, if you know. "
        "Use 'episode' when Espen says the next episode starts (starts_now true, the default; "
        "episode: its number if known), or tells you which episode this is (starts_now false). Use "
        "'stop' when you're done watching or taking a break. Starting again within a few hours "
        "carries on with the same film and its notes, unless you give a different title; to carry "
        "on with the next episode, start with its number. Each episode gets your own recap when "
        "the next one starts or you stop, and you keep notes on the show as a whole; they come "
        "back when you watch it again. 'notes' (with title, and episode for one episode's recap) "
        "reads them any time, e.g. when Espen brings up something you watched."),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "stop", "episode", "notes"]},
            "where": {"type": "string", "enum": ["tv", "pc"]},
            "title": {"type": "string"},
            "episode": {"type": "integer"},
            "starts_now": {"type": "boolean"},
        },
        "required": ["action"],
    },
}
PICTURE_GONE = "(You saw this earlier; the picture itself is no longer in front of you.)"

# Where the pieces of her reply go as she writes it (Brains.ask(on_text=...)), for this turn
# only: set per task, so her diary request, which runs in a task of its own, is never spoken.
_ON_TEXT: ContextVar[Callable[[str], Awaitable[None]] | None] = ContextVar("lola_on_text", default=None)
# Pictures shown to her with this turn's words (Brains.ask(images=...)), e.g. a photo he sent.
_SHOWN: ContextVar[tuple[bytes, ...]] = ContextVar("lola_shown", default=())
# This is one of her turns (Brains.ask), not her diary request: in active mode it gets what her eyes see.
_EYES_TURN: ContextVar[bool] = ContextVar("lola_eyes_turn", default=False)


# ---------- her agent's settings (Home Assistant's config folder) ----------

@dataclass
class AgentSettings:
    prompt: str                  # never logged
    options: dict[str, Any]      # model settings, Home Assistant's defaults filled in
    apis: list[str] = field(default_factory=list)   # the LLM APIs her agent uses (its tools)

    @property
    def model(self) -> str:
        return str(self.options.get("chat_model") or HA_DEFAULTS["chat_model"])


def with_brain_options(settings: AgentSettings) -> AgentSettings:
    """This brain's own model and effort, where the add-on options give them."""
    model = os.environ.get(MODEL_ENV, "").strip()
    effort = os.environ.get(EFFORT_ENV, "").strip().lower()
    if model:
        settings.options["chat_model"] = model
    if effort and effort != "agent":
        settings.options["thinking_effort"] = effort
    return settings


def _storage(name: str) -> dict:
    return json.loads((STORAGE / name).read_text(encoding="utf-8"))


def read_agent_settings(agent_id: str) -> AgentSettings:
    """Her Home Assistant agent's prompt, model settings and LLM APIs. agent_id is the
    agent's entity (conversation.…) or, the older way, its config entry id."""
    entry_id, subentry_id = agent_id, None
    if "." in agent_id:
        for entity in _storage("core.entity_registry")["data"]["entities"]:
            if entity.get("entity_id") == agent_id:
                entry_id, subentry_id = entity.get("config_entry_id"), entity.get("config_subentry_id")
                break
        else:
            raise LookupError(f"{agent_id} isn't in Home Assistant's entity registry")
    entry = next((e for e in _storage("core.config_entries")["data"]["entries"]
                  if e.get("entry_id") == entry_id), None)
    if entry is None or entry.get("domain") != "anthropic":
        raise LookupError(f"{agent_id} isn't a Claude (Anthropic) agent")
    talks = [s for s in entry.get("subentries") or [] if s.get("subentry_type") == "conversation"]
    sub = next((s for s in talks if s.get("subentry_id") == subentry_id), None)
    if sub is None and subentry_id is None and talks:
        sub = talks[0]
    if sub is None:
        raise LookupError(f"couldn't find the settings of {agent_id}")
    data = dict(sub.get("data") or {})
    prompt = str(data.pop("prompt", "") or "")
    apis = data.pop("llm_hass_api", None) or []
    if isinstance(apis, str):
        apis = [apis]
    return AgentSettings(prompt=prompt, options=HA_DEFAULTS | data, apis=[str(a) for a in apis])


# ---------- her Home Assistant tools (Home Assistant's MCP server) ----------

def _tool_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:128] or "tool"


class HATools:
    """Her Home Assistant tools for one turn: one MCP session per LLM API her agent uses."""

    def __init__(self, apis: list[str]) -> None:
        self.apis = apis
        self.schemas: list[dict] = []
        self._by_name: dict[str, tuple[Any, str]] = {}   # name she uses → (session, MCP name)
        self._sessions: dict[str, Any] = {}
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> "HATools":
        import httpx
        from mcp import ClientSession
        from mcp.client import streamable_http
        headers = {"Authorization": f"Bearer {os.environ.get('SUPERVISOR_TOKEN', '')}"}
        try:
            http = None
            if hasattr(streamable_http, "streamable_http_client"):   # newer mcp
                http = await self._stack.enter_async_context(httpx.AsyncClient(
                    headers=headers, timeout=httpx.Timeout(20.0, read=120.0), follow_redirects=True))
            for api in self.apis:
                url = f"{MCP_BASE}/{api}"
                read, write, _ = await self._stack.enter_async_context(
                    streamable_http.streamable_http_client(url, http_client=http) if http is not None
                    else streamable_http.streamablehttp_client(url, headers=headers, timeout=20))
                session = await self._stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                self._sessions[api] = session
                for tool in (await session.list_tools()).tools:
                    name = _tool_name(tool.name)
                    if name in self._by_name:
                        name = _tool_name(f"{api}__{tool.name}")
                    self._by_name[name] = (session, tool.name)
                    self.schemas.append({
                        "name": name,
                        "description": tool.description or "",
                        "input_schema": tool.inputSchema or {"type": "object", "properties": {}},
                    })
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stack.aclose()

    def has(self, name: str) -> bool:
        return name in self._by_name

    def drop(self, name: str) -> bool:
        """Leave a tool out (one the add-on does itself). Returns whether it was there."""
        found = [n for n in self._by_name if n == name or n.endswith(f"__{name}")]
        for n in found:
            del self._by_name[n]
        self.schemas = [s for s in self.schemas if s["name"] not in found]
        return bool(found)

    async def instructions(self) -> str:
        """Each LLM API's own instructions (what Home Assistant puts in her agent's prompt)."""
        parts = []
        for session in self._sessions.values():
            for prompt in (await session.list_prompts()).prompts:
                got = await session.get_prompt(prompt.name)
                parts += [m.content.text for m in got.messages if getattr(m.content, "text", None)]
        return "\n".join(parts)

    async def call(self, name: str, arguments: dict) -> tuple[str, bool]:
        session, real_name = self._by_name[name]
        result = await session.call_tool(real_name, arguments)
        text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
        return text, bool(getattr(result, "isError", False))


class _NoTools:
    schemas: list[dict] = []

    async def __aenter__(self) -> "_NoTools":
        return self

    async def __aexit__(self, *exc) -> None:
        pass

    def has(self, name: str) -> bool:
        return False

    def drop(self, name: str) -> bool:
        return False

    async def instructions(self) -> str:
        return ""


# ---------- the brain ----------

def _supported(capabilities: Any, *path: str) -> bool:
    node = capabilities
    for part in path:
        node = getattr(node, part, None)
        if node is None:
            return False
    return bool(getattr(node, "supported", False))


def _caption(look: dict) -> str:
    what = look.get("what")
    if what == "just_happened":
        text = (f"Espen's screen just before he started talking: {look.get('frames')} picture(s), "
                "oldest first (about 6, 3 and half a second before).")
    elif what == "pointer":
        text = "A close-up round Espen's mouse pointer, then his whole screen with the pointer circled in red."
    else:
        text = "Espen's screen right now."
    if look.get("app"):
        text += f" App: {look['app']}."
    if look.get("title"):
        text += f" Window: {look['title']}."
    return text


def _camera_caption(look: dict) -> str:
    if look.get("camera") == "webcam":
        return "Through the room webcam, just now."
    if look.get("kind") == "photo":
        age = int(look.get("age_s") or 0)
        when = "just now" if age < 60 else f"{age // 60} minute{'s' if age >= 120 else ''} ago"
        return f"A photo Espen sent you from his phone ({when})."
    return "Through Espen's phone camera, just now."


def _block_type(block: Any) -> str | None:
    return block.get("type") if isinstance(block, dict) else getattr(block, "type", None)


def _holds(message: dict, lists: list[list]) -> bool:
    """Whether one of these block lists is this message's content, or a tool result's in it."""
    content = message.get("content")
    if not isinstance(content, list):
        return False
    return any(content is b for b in lists) or any(
        isinstance(blk, dict) and any(blk.get("content") is b for b in lists) for blk in content)


def _thinking_text(args: dict) -> str:
    thinking = args.get("thinking") or {}
    effort = (args.get("output_config") or {}).get("effort")
    return " ".join(filter(None, ["thinking", thinking.get("type", "default"), effort,
                                  "(drops stale thinking)" if "block_binding" in thinking else ""]))


def _image(jpeg: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(jpeg).decode("ascii")}}


class ClaudeBrain(HAConversationAgent):
    """Her agent's conversation logic, with Claude asked directly (see the module docstring)."""

    label = "direct brain"

    def __init__(self) -> None:
        super().__init__()
        self.acted = False          # this turn used a Home Assistant tool (so no second try elsewhere)
        self.spoke = False          # this turn's reply has started being spoken (likewise)
        self._first_words: float | None = None
        self._client = None
        self._capabilities: dict[str, Any] = {}
        self._no_binding: set[str] = set()   # models that refused thinking.block_binding
        self._conversation: str | None = None
        self._settings: AgentSettings | None = None
        self._system = ""
        self._args: dict[str, Any] = {}
        self._history: list[dict] = []
        self._pictures: list[tuple[int, list[dict]]] = []   # (her turn, the tool result's blocks)
        self._turns = 0
        self._tools_key: str | None = None   # her tools as last sent in this conversation
        self._view_blocks: list[dict] | None = None   # where her last whole view from her eyes is
        self._typed_at: float | None = None   # when he last wrote to her (chat.py)

    # ----- one turn -----

    async def ask(self, text: str, context: str, situation: str = "", kind: str = "speech", aside: str = "",
                  where: str = "") -> str:
        if kind == "typed":
            self._typed_at = time.monotonic()
        return await super().ask(text, context, situation, kind=kind, aside=aside, where=where)

    def _typed_lately(self) -> bool:
        return self._typed_at is not None and time.monotonic() - self._typed_at < TYPED_IDLE_S

    async def _send(self, text: str, conversation: str | None) -> dict:
        self.acted = self.spoke = False
        self._first_words = None
        mark, pictures_mark, view_mark = len(self._history), len(self._pictures), self._view_blocks
        t0 = time.monotonic()
        try:
            settings = (with_brain_options(await asyncio.to_thread(read_agent_settings, PERSONA.second_agent))
                        if conversation is None or conversation != self._conversation else self._settings)
            async with (HATools(settings.apis) if settings.apis else _NoTools()) as tools:
                look = tools.drop(LOOK_TOOL_NAME)   # she looks through the add-on instead (sees the pictures)
                tools.drop(OLD_CAMERA_SCRIPT)       # likewise: look_through_camera
                if conversation is None or conversation != self._conversation:
                    await self._start(settings, tools)
                    mark, pictures_mark = 0, 0
                self._turns += 1
                self._forget_old_pictures()
                now = memory.now()
                content = [
                    {"type": "text", "text": f"Current time is {now:%H:%M:%S}. Today's date is {now:%Y-%m-%d}."},
                    {"type": "text", "text": text},
                ]
                shown = _SHOWN.get()
                if shown:
                    content += [_image(jpeg) for jpeg in shown]
                watching, film, watch_mark = WATCH.for_turn()   # watching a film together: what's new in it
                if watching:
                    content += [{"type": "text", "text": watching}] + [_image(jpeg) for jpeg in film]
                seeing, view, eyes_mark = ("", [], None)
                if _EYES_TURN.get() and not shown:   # active mode: what's in front of her (eyes.py)
                    await EYES.settled()   # (the camera may still be following her last close look)
                    seeing, view, eyes_mark = EYES.for_turn(fresh=not self._has_view())
                if seeing:
                    content += [{"type": "text", "text": seeing}] + [_image(jpeg) for jpeg in view]
                if view or (shown and EYES.is_her_look(shown)):   # (the whole view is in this turn)
                    self._view_blocks = content
                if shown or film or view:
                    self._pictures.append((self._turns, content))
                self._history.append({"role": "user", "content": content})
                speech, used = await self._answer(tools, ([LOOK_TOOL] if look else []) + self._own_tools() + tools.schemas)
                WATCH.told(watch_mark)
                EYES.told(eyes_mark)
        except BaseException:
            # A failed or dropped turn leaves no trace, so the next one starts clean.
            del self._history[mark:]
            del self._pictures[pictures_mark:]
            self._view_blocks = view_mark if mark else None
            self._told = self._told_work = ""   # tell her the situation again next time
            raise
        first = f", first words after {self._first_words - t0:.1f}s" if self._first_words else ""
        logger.info(f"🧠✨ {self._settings.model}: {time.monotonic() - t0:.1f}s{first}, {used['rounds']} call(s), "
                    f"input {used['input']} (+{used['cache_read']} cached, {used['cache_write']} newly cached), "
                    f"output {used['output']}")
        return {"conversation_id": self._conversation, "response": {"speech": {"plain": {"speech": speech}}}}

    async def _start(self, settings: AgentSettings, tools) -> None:
        """A new conversation: her prompt as her agent would have it, plus her tools' instructions
        (as Home Assistant puts them together; the clock goes in each turn instead, so this
        part stays the same and can be cached)."""
        prompt = await self._render(settings.prompt or HA_DEFAULT_PROMPT)
        self._system = "\n".join(filter(None, [prompt, await tools.instructions()]))
        self._args = await self._model_args(settings)
        self._settings = settings
        self._conversation = f"direct-{uuid.uuid4().hex[:16]}"
        self._history, self._pictures, self._turns, self._tools_key = [], [], 0, None
        self._view_blocks = None
        WATCH.new_conversation()   # (a new conversation hasn't had the film's notes)
        logger.info(f"🧠✨ direct brain, new conversation: {settings.model} ({_thinking_text(self._args)}), "
                    f"her prompt {len(prompt)} characters, "
                    f"tools from {', '.join(settings.apis) or 'nothing'} ({len(tools.schemas)})")

    async def _answer(self, tools, schemas: list[dict]) -> tuple[str, dict]:
        """Ask Claude, using tools until she has her answer. Returns (what she says, token use).

        With an on_text for this turn (_ON_TEXT), every piece of text goes out as it's
        written, also what she says before using a tool ("let me look"), and all of it is
        what she said. Without one, as from her agent: only the last message's text."""
        used = {"rounds": 0, "input": 0, "cache_read": 0, "cache_write": 0, "output": 0}
        on_text = _ON_TEXT.get()
        spoken: list[str] = []
        state = {"new_round": False}
        tags = DriftTags(EYES.drift)   # "[eyes C3]": her eyes wander while she talks (never spoken)

        async def say(piece: str, last: bool = False) -> None:
            piece = tags.end() if last else tags.feed(piece)
            if not piece:
                return
            if state["new_round"] and spoken and not spoken[-1][-1:].isspace() and not piece[:1].isspace():
                piece = " " + piece   # between what she said before a tool and after it
            state["new_round"] = False
            if self._first_words is None and piece.strip():
                self._first_words = time.monotonic()
            spoken.append(piece)
            self.spoke = True
            await on_text(piece)
        request = {**self._args, "system": self._system}
        if "cache_control" in request:
            # Her prompt and tools are cached on their own as well, so a change further on in
            # the conversation (old pictures taken out) still reuses them. While they watch a
            # film, or he writes to her, turns come minutes apart: an hour then (both alike, as the
            # API wants).
            cache = {"type": "ephemeral", "ttl": "1h"} if WATCH.on or self._typed_lately() else {"type": "ephemeral"}
            request["cache_control"] = cache
            if self._system:
                request["system"] = [{"type": "text", "text": self._system, "cache_control": dict(cache)}]
        if schemas or self._server_tools():
            request["tools"] = schemas + self._server_tools()
        self._check_tools(request.get("tools") or [])
        for _ in range(MAX_ROUNDS):
            state["new_round"] = True
            message = await self._ask_claude(request, say if on_text else None)
            if on_text:
                await say("", last=True)
            used["rounds"] += 1
            usage = message.usage
            used["input"] += usage.input_tokens or 0
            used["cache_read"] += getattr(usage, "cache_read_input_tokens", 0) or 0
            used["cache_write"] += getattr(usage, "cache_creation_input_tokens", 0) or 0
            used["output"] += usage.output_tokens or 0
            self._history.append({"role": "assistant", "content": message.content})
            if message.stop_reason == "refusal":   # (newer models decline in more areas)
                self._history.pop()
                category = getattr(getattr(message, "stop_details", None), "category", None)
                logger.warning(f"🧠✨ {request['model']} declined this turn ({category or 'no category given'})")
                said = "".join(spoken).strip()
                if not said:
                    raise RuntimeError(f"Claude declined ({category or 'no category given'})")
                self._history.append({"role": "assistant", "content": [{"type": "text", "text": said}]})
                return said, used
            if message.stop_reason == "tool_use":
                results = [await self._use_tool(block, tools)
                           for block in message.content if block.type == "tool_use"]
                self._history.append({"role": "user", "content": results})
                continue
            if message.stop_reason == "pause_turn":   # a long web search: let it carry on
                continue
            if message.stop_reason not in ("end_turn", "stop_sequence"):
                logger.warning(f"🧠✨ her answer stopped early: {message.stop_reason}")
            if on_text is not None:
                return "".join(spoken).strip(), used
            said = "".join(b.text for b in message.content if b.type == "text")
            return (tags.feed(said) + tags.end()).strip(), used
        raise RuntimeError(f"no answer after {MAX_ROUNDS} calls")

    async def _use_tool(self, block, tools) -> dict:
        result: dict[str, Any] = {"type": "tool_result", "tool_use_id": block.id}
        arguments = block.input if isinstance(block.input, dict) else {}
        try:
            if block.name == LOOK_TOOL_NAME:
                result["content"] = await self._look(str(arguments.get("what") or "screen"))
            elif block.name == CAMERA_TOOL_NAME:
                camera = str(arguments.get("camera") or "phone")
                result["content"] = await (self._eyes({"do": "look"}) if camera == "webcam" and EYES.configured
                                           else self._camera(camera))
            elif block.name == EYES_TOOL_NAME and EYES.configured:
                result["content"] = await self._eyes(arguments)
            elif block.name == WATCH_TOOL_NAME:
                result["content"] = await self._watch(arguments)
            elif block.name == long_memory.TOOL_NAME:
                result["content"] = await asyncio.to_thread(
                    long_memory.search, str(arguments.get("words") or ""),
                    str(arguments.get("from") or ""), str(arguments.get("to") or ""))
                logger.info("🧠✨ she thought back (searched her older memories)")
            elif tools.has(block.name):
                self.acted = True
                text, error = await tools.call(block.name, arguments)
                result["content"] = text or "Done."
                if error:
                    result["is_error"] = True
            else:
                result["content"], result["is_error"] = f"There's no tool called {block.name}.", True
        except Exception as e:
            logger.warning(f"🧠✨ tool {block.name} failed: {e!r}")
            result["content"], result["is_error"] = f"That didn't work: {e}", True
        return result

    async def _look(self, what: str) -> list[dict] | str:
        look, frames = await PC_LINK.look_with_frames(what)
        if not look.get("ok"):
            return str(look.get("reason") or "You couldn't look just now.")
        blocks: list[dict] = [{"type": "text", "text": _caption(look)}] + [_image(jpeg) for jpeg in frames]
        self._pictures.append((self._turns, blocks))
        return blocks

    async def _camera(self, camera: str) -> list[dict] | str:
        look, frames = await CAMERAS.look_with_frames(camera)
        if not look.get("ok"):
            return str(look.get("reason") or "You couldn't look just now.")
        blocks: list[dict] = [{"type": "text", "text": _camera_caption(look)}] + [_image(jpeg) for jpeg in frames]
        self._pictures.append((self._turns, blocks))
        return blocks

    async def _eyes(self, arguments: dict) -> list[dict] | str:
        seen = await EYES.use(arguments)
        if not seen.pictures:
            return seen.text
        blocks: list[dict] = [{"type": "text", "text": seen.text}] + [_image(jpeg) for jpeg in seen.pictures]
        self._pictures.append((self._turns, blocks))
        if seen.view is not None:   # (the whole view: her next turn needn't bring it again)
            self._view_blocks = blocks
            EYES.note_seen_view(seen)
        return blocks

    def _has_view(self) -> bool:
        """Her last whole view from her eyes is still in front of her (not left with old pictures)."""
        return self._view_blocks is not None and any(b.get("type") == "image" for b in self._view_blocks)

    def _own_tools(self) -> list[dict]:
        """The tools the add-on does itself (not Home Assistant's)."""
        if EYES.configured:
            return [PHONE_TOOL, EYES_TOOL, WATCH_TOOL, long_memory.TOOL]
        return [CAMERA_TOOL, WATCH_TOOL, long_memory.TOOL]

    async def _watch(self, arguments: dict) -> str:
        episode = arguments.get("episode")
        try:
            episode = int(episode) if episode not in (None, "") else None
        except (TypeError, ValueError):
            episode = None
        if arguments.get("action") == "notes":
            return show_notes.read(str(arguments.get("title") or WATCH.title or ""), episode)
        if arguments.get("action") == "episode":
            return await WATCH.mark_episode(episode, starts_now=arguments.get("starts_now") is not False)
        if arguments.get("action") == "stop":
            if not WATCH.on:
                return "You weren't watching anything."
            await WATCH.stop("she stopped it")
            return "Stopped watching. Your recap and notes are being written quietly."
        title = arguments.get("title")
        ok, said = await WATCH.start(arguments.get("where"), str(title) if title is not None else None, episode)
        return said if ok else f"Couldn't start watching: {said}"

    async def quiet_request(self, text: str, kind: str, only_open: bool = False,
                            covers_conversation: bool = False) -> str | None:
        """A request that's never said aloud (her notes on a show, her diary entry on watching:
        watch_mode.py): in her conversation if one is open, after any turn going on. Returns her
        reply (None with only_open when no conversation is open). (Not her conversation's own
        turn: it doesn't keep the conversation open.) covers_conversation: it was a diary entry
        on the conversation so far, so its end gets none unless Espen says more."""
        _ON_TEXT.set(None)
        _SHOWN.set(())
        _EYES_TURN.set(False)
        async with self._lock:
            conversation = self._conversation_id
            if only_open and conversation is None:
                return None
            data = await self._send(text, conversation)
            reply = _speech(data)
            memory.log_turn(data.get("conversation_id") or conversation, kind, "", text, reply)
            if covers_conversation:
                self._espen_spoke = False
            return reply

    def _idle_s(self) -> float:
        """While they watch a film (and early in a break), or he writes to her, her conversation
        stays open between turns."""
        return max(WATCH.conversation_idle_s() or super()._idle_s(), TYPED_IDLE_S if self._typed_lately() else 0)

    def _forget_old_pictures(self) -> None:
        """Old pictures make way for a note, all together, once the oldest has stayed
        PICTURE_TURNS + PICTURE_BATCH turns (see the module docstring)."""
        if not self._pictures or self._turns - self._pictures[0][0] < PICTURE_TURNS + PICTURE_BATCH:
            return
        old = [blocks for turn, blocks in self._pictures if self._turns - turn >= PICTURE_TURNS]
        self._pictures = [(turn, blocks) for turn, blocks in self._pictures if self._turns - turn < PICTURE_TURNS]
        for blocks in old:
            blocks[:] = [b for b in blocks if b.get("type") != "image"] + [{"type": "text", "text": PICTURE_GONE}]
        edited = next((i for i, m in enumerate(self._history) if _holds(m, old)), None)
        if edited is not None:
            gone = self._drop_thinking(edited)
            logger.info(f"🧠✨ {len(old)} old picture set(s) left her conversation"
                        + (f", {gone} thinking block(s) after them too" if gone else ""))

    def _drop_thinking(self, start: int = 0) -> int:
        """Takes her thinking out of the conversation from history[start] on: each thinking
        block is tied to everything before it, and that has changed. (Taking out all the
        blocks from some point on is allowed; one from the middle isn't.) Returns how many."""
        gone = 0
        for message in self._history[start:]:
            if message["role"] != "assistant":
                continue
            content = message["content"]
            kept = [b for b in content if _block_type(b) not in ("thinking", "redacted_thinking")]
            if len(kept) != len(content):
                gone += len(content) - len(kept)
                message["content"] = kept or [{"type": "text", "text": "…"}]
        return gone

    def _check_tools(self, tools: list[dict]) -> None:
        """Her tools are part of what her thinking is tied to: if they changed since the last
        turn (Home Assistant's own tools changed), the thinking so far is taken out."""
        key = json.dumps(sorted(tools, key=lambda t: str(t.get("name"))), sort_keys=True, default=str)
        if self._tools_key is not None and key != self._tools_key:
            gone = self._drop_thinking()
            logger.info(f"🧠✨ her tools changed mid-conversation" + (f": {gone} thinking block(s) taken out" if gone else ""))
        self._tools_key = key

    # ----- Claude -----

    def _anthropic(self):
        if self._client is None:
            key = os.environ.get(API_KEY_ENV, "")
            if not key:
                raise RuntimeError("no API key for the direct brain (lola_brain_api_key)")
            import anthropic   # here, so the add-on runs on without it if it's missing
            self._client = anthropic.AsyncAnthropic(api_key=key, base_url=os.environ.get(BASE_URL_ENV) or None,
                                                    timeout=REQUEST_TIMEOUT_S, max_retries=1)
        return self._client

    async def _ask_claude(self, request: dict, on_text: Callable[[str], Awaitable[None]] | None):
        """One call. If the model won't take thinking.block_binding, once more without it
        (and never again with that model)."""
        try:
            return await self._call({**request, "messages": self._history}, on_text)
        except Exception as e:
            thinking = request.get("thinking") or {}
            if (getattr(e, "status_code", None) != 400 or "block_binding" not in thinking
                    or not re.search(r"block_binding|thinking-binding|prefix_mismatch", str(e))):
                raise
            logger.warning(f"🧠✨ {request['model']} won't take block_binding, so asking without it: {e}")
            self._no_binding.add(request["model"])
            for args in (request, self._args):
                if isinstance(args.get("thinking"), dict):
                    args["thinking"] = {k: v for k, v in args["thinking"].items() if k != "block_binding"}
                args.pop("extra_headers", None)
            return await self._call({**request, "messages": self._history}, on_text)

    async def _call(self, request: dict, on_text: Callable[[str], Awaitable[None]] | None = None):
        async with self._anthropic().messages.stream(**request) as stream:
            if on_text is not None:
                async for piece in stream.text_stream:
                    await on_text(piece)
            return await stream.get_final_message()

    async def _end_after_quiet(self, conversation: str | None) -> None:
        _ON_TEXT.set(None)   # her diary entry is never said out loud
        _SHOWN.set(())       # (and the turn's pictures aren't shown again with the diary request)
        _EYES_TURN.set(False)   # (nor what her eyes see)
        await super()._end_after_quiet(conversation)

    async def _model_args(self, settings: AgentSettings) -> dict[str, Any]:
        """Model, length, thinking, effort and caching, decided the way Home Assistant's agent decides."""
        options, model = settings.options, settings.model
        if model not in self._capabilities:
            try:
                self._capabilities[model] = getattr(await self._anthropic().models.retrieve(model), "capabilities", None)
            except Exception as e:
                logger.warning(f"🧠✨ couldn't look up {model}'s capabilities: {e!r}")
                return await self._fallback_args(settings)
        caps = self._capabilities[model]
        args: dict[str, Any] = {"model": model, "max_tokens": int(options["max_tokens"])}
        effort = str(options.get("thinking_effort") or "low")
        if _supported(caps, "thinking", "types", "adaptive"):
            if effort != "none":
                args["thinking"] = {"type": "adaptive"}
                args["output_config"] = {"effort": effort}
            elif _supported(caps, "thinking", "types", "disabled"):
                args["thinking"] = {"type": "disabled"}
            elif _supported(caps, "thinking", "types", "between_tools"):
                args["thinking"] = {"type": "between_tools"}   # (Sonnet 5.5's "off")
            else:   # thinking can't be turned off on this model: as little as it gets
                args["thinking"] = {"type": "adaptive"}
                args["output_config"] = {"effort": "low"}
            if args["thinking"]["type"] == "adaptive" and model not in self._no_binding:
                # Thinking that no longer fits the conversation (an earlier part changed in a
                # way not handled here) is dropped instead of failing the request.
                args["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
                args["extra_headers"] = {"anthropic-beta": BINDING_BETA}
        else:
            budget = int(options.get("thinking_budget") or 0)
            if _supported(caps, "thinking", "types", "enabled") and budget >= 1024:
                args["thinking"] = {"type": "enabled", "budget_tokens": budget}
            if _supported(caps, "effort"):
                args["output_config"] = {"effort": effort}
        if options.get("prompt_caching") != "off":
            args["cache_control"] = {"type": "ephemeral"}   # the whole conversation so far, pictures too
        return args

    async def _fallback_args(self, settings: AgentSettings) -> dict[str, Any]:
        """Without the model's capabilities, the plain settings (as Home Assistant does then)."""
        args: dict[str, Any] = {"model": settings.model, "max_tokens": int(settings.options["max_tokens"])}
        if settings.options.get("prompt_caching") != "off":
            args["cache_control"] = {"type": "ephemeral"}
        return args

    def _server_tools(self) -> list[dict]:
        """Web search and fetch, if her agent has them on (run by Anthropic, not here)."""
        options = self._settings.options if self._settings else {}
        tools: list[dict] = []
        if options.get("web_search"):
            search: dict[str, Any] = {"type": "web_search_20250305", "name": "web_search",
                                      "max_uses": int(options.get("web_search_max_uses") or 5)}
            if options.get("user_location"):
                search["user_location"] = {"type": "approximate", **{
                    k: options.get(k, "") for k in ("city", "region", "country", "timezone")}}
            tools.append(search)
        if options.get("web_fetch"):
            tools.append({"type": "web_fetch_20250910", "name": "web_fetch",
                          "max_uses": int(options.get("web_fetch_max_uses") or 5)})
        return tools

    # ----- Home Assistant -----

    async def _render(self, prompt: str) -> str:
        return await render_prompt(prompt)


async def render_prompt(prompt: str) -> str:
    """Her prompt is a template, as in her agent: Home Assistant renders it."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
        async with http.get(f"{HA_API}/config", headers=_headers()) as r:
            ha_name = (await r.json()).get("location_name", "") if r.status == 200 else ""
        body = {"template": prompt, "variables": {"ha_name": ha_name, "user_name": USER_NAME}}
        async with http.post(f"{HA_API}/template", json=body, headers=_headers()) as r:
            if r.status != 200:
                raise RuntimeError(f"Home Assistant couldn't render her prompt: HTTP {r.status}")
            return await r.text()


# ---------- a request outside her conversations, as her ----------

_aside_brain: ClaudeBrain | None = None   # (its API client and what it knows of models)


async def ask_aside(text: str | list[dict], tool: dict, max_tokens: int = 16000, effort: str | None = None,
                    timeout_s: float = 300, quick: bool = False, cache_ttl: str | None = None) -> tuple[dict, dict]:
    """One request outside her conversations, as her: her own prompt (rendered as her agent
    would) and model, text as the only message (or content blocks: text and pictures), and one
    tool she answers with. Used for her nightly memory sorting (long_memory.py) and her recap of
    each episode they watch (watch_mode.py), which run whether or not this brain answers her
    conversations, as long as it has its API key. effort: her thinking effort at least this,
    where she thinks adaptively. quick: as little thinking as her model allows (a glance).
    cache_ttl: "1h" keeps her prompt cached an hour, not five minutes, and nothing else is
    cached (for requests minutes apart). Returns (what she put in the tool, token use); raises
    if she declined or didn't use the tool. Her prompt is never logged."""
    global _aside_brain
    brain = _aside_brain = _aside_brain or ClaudeBrain()
    settings = with_brain_options(await asyncio.to_thread(read_agent_settings, PERSONA.second_agent))
    system = await render_prompt(settings.prompt or HA_DEFAULT_PROMPT)
    args = await brain._model_args(settings)
    args["max_tokens"] = max(int(args.get("max_tokens") or 0), max_tokens)
    order = ["low", "medium", "high", "xhigh", "max"]
    current = (args.get("output_config") or {}).get("effort")
    adaptive = (args.get("thinking") or {}).get("type") == "adaptive"
    if effort and adaptive and current in order \
            and effort in order and order.index(current) < order.index(effort):
        args["output_config"] = {**args["output_config"], "effort": effort}
    if quick and adaptive:
        args["output_config"] = {**(args.get("output_config") or {}), "effort": "low"}
    block = {"type": "text", "text": system}
    if "cache_control" in args:
        block["cache_control"] = {"type": "ephemeral", "ttl": cache_ttl} if cache_ttl else {"type": "ephemeral"}
        if cache_ttl:
            args.pop("cache_control")   # (the rest differs every time: not worth writing to the cache)
    request = {**args, "system": [block], "tools": [tool], "messages": [{"role": "user", "content": text}]}
    client = brain._anthropic().with_options(timeout=timeout_s, max_retries=2)

    async def call(req: dict):
        async with client.messages.stream(**req) as stream:
            return await stream.get_final_message()
    try:
        message = await call(request)
    except Exception as e:
        thinking = request.get("thinking") or {}
        if getattr(e, "status_code", None) != 400 or "block_binding" not in thinking:
            raise
        request["thinking"] = {k: v for k, v in thinking.items() if k != "block_binding"}
        request.pop("extra_headers", None)
        message = await call(request)
    usage = message.usage
    used = {"input": usage.input_tokens or 0, "output": usage.output_tokens or 0,
            "cache_read": getattr(usage, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(usage, "cache_creation_input_tokens", 0) or 0}
    if message.stop_reason == "refusal":
        raise RuntimeError("she declined this request")
    if message.stop_reason == "max_tokens":
        raise RuntimeError(f"her answer didn't fit in {request['max_tokens']} tokens")
    for part in message.content:
        if part.type == "tool_use" and part.name == tool["name"] and isinstance(part.input, dict):
            return part.input, used
    raise RuntimeError(f"she answered without using {tool['name']} (stopped: {message.stop_reason})")


async def glance(text: str, picture: bytes) -> str:
    """Her quiet glance before a look of her own (eyes.py): where in the picture she'd like to
    look properly (a square, "here" or "nothing"). Never spoken, and not in her conversation.
    Her prompt stays cached an hour: glances come minutes apart."""
    answer, used = await ask_aside([{"type": "text", "text": text}, _image(picture)], EYES_GLANCE_TOOL,
                                   max_tokens=2000, timeout_s=60, quick=True, cache_ttl="1h")
    logger.info(f"👁️ her glance: {str(answer.get('at') or '')[:12]!r} (input {used['input']}, "
                f"+{used['cache_read']} cached, {used['cache_write']} newly cached, output {used['output']})")
    return str(answer.get("at") or "")


# ---------- which brain answers ----------

class DirectMode:
    """Whether the direct brain is wanted: it has a key, and its switch is on."""

    def __init__(self) -> None:
        self._was: bool | None = None

    @property
    def configured(self) -> bool:
        return bool(os.environ.get(API_KEY_ENV) and PERSONA.second_agent)

    async def wanted(self) -> bool:
        on = False
        if self.configured:
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as http:
                    async with http.get(f"{HA_API}/states/{SWITCH}", headers=_headers()) as r:
                        on = r.status == 200 and (await r.json()).get("state") == "on"
            except Exception as e:
                logger.warning(f"🧠✨ couldn't read {SWITCH}: {e!r} (her agent answers)")
        if on != self._was:
            logger.info(f"🧠✨ direct brain {'on' if on else 'off'}"
                        + ("" if self.configured else " (no lola_brain_api_key set)"))
            self._was = on
        return on


DIRECT = DirectMode()


class Brains:
    """Her two brains, used like the agent: the direct one while its switch is on, her
    Home Assistant agent otherwise, and for any turn the direct one can't answer."""

    def __init__(self) -> None:
        self.agent = HAConversationAgent()
        self.direct = ClaudeBrain()
        self._last: HAConversationAgent = self.agent

    @property
    def conversation(self) -> str | None:
        return self._last.conversation

    async def ask(self, text: str, context: str, situation: str = "", kind: str = "speech", aside: str = "",
                  on_text: Callable[[str], Awaitable[None]] | None = None, images: list[bytes] | None = None,
                  where: str = "", eyes: bool = True) -> str:
        """on_text: gets each piece of her reply as it's written, to be spoken at once (only
        the direct brain streams; her agent's reply comes back whole, for the caller to speak).
        images: JPEGs she's shown with the words. Only the direct brain can see them, so then
        there's no falling back to her agent (it raises instead).
        where: see HAConversationAgent.ask. eyes: whether the turn may bring what's in front of
        her eyes (in active mode).
        Returns all she said."""
        direct = await DIRECT.wanted()
        if images and not direct:
            raise RuntimeError("only her direct brain can see pictures, and it's off")
        if direct:
            self.direct.acted = self.direct.spoke = False
            token, shown = _ON_TEXT.set(on_text), _SHOWN.set(tuple(images or ()))
            looking = _EYES_TURN.set(eyes)
            try:
                reply = await self.direct.ask(text, context, situation, kind=kind, aside=aside, where=where)
                self._last = self.direct
                return reply
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # She may already have switched something, or said part of her answer:
                # asking her agent now would do it twice. (And her agent can't see pictures.)
                if self.direct.acted or self.direct.spoke or images:
                    why = "using a tool" if self.direct.acted else "starting to speak" if self.direct.spoke else "being shown a picture"
                    logger.warning(f"🧠✨ direct brain failed after {why}: {e!r}")
                    raise
                logger.warning(f"🧠✨ direct brain failed, her agent answers this turn: {e!r}")
            finally:
                _ON_TEXT.reset(token)
                _SHOWN.reset(shown)
                _EYES_TURN.reset(looking)
        self._last = self.agent
        return await self.agent.ask(text, context, situation, kind=kind, aside=aside, where=where)
