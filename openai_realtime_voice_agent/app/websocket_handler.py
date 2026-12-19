"""WebSocket handler for managing WebSocket connections and pipelines."""
import asyncio
import json
import logging
import re
import time
import uuid
from typing import Optional, Callable, Awaitable, Dict

from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.transports.websocket.server import WebsocketServerTransport, WebsocketServerParams
from pipecat.services.openai.realtime.llm import OpenAIRealtimeLLMService

from pipecat.processors.frame_processor import FrameProcessor, FrameDirection
from pipecat.frames.frames import Frame, InputAudioRawFrame, OutputAudioRawFrame, StartFrame, EndFrame, ErrorFrame
from pipecat.audio.utils import create_stream_resampler
from pipecat.services.openai.realtime import events as openai_rt_events

from app.raw_audio_serializer import RawAudioSerializer
from app.session_manager import SessionManager
from app.audio_recording_service import AudioRecordingService
from app.phase_emitter import PhaseEmitter, STALE_AUDIO, TURN_LIVENESS
from app.persona import CONFIG as PERSONA, SECOND, STATE as PERSONA_STATE, TtsGate
from app.avatar import HUB as AVATAR, AvatarTags, AvatarTap, ReplyTags
from app.avatar_body import TOUCH_NOTE_S, avatar_instructions, body_tag_action, describe_activity
from app.cameras import CAMERAS
from app.chat import CHAT
from app.claude_brain import DIRECT, Brains, glance as eyes_glance
from app.door import DOOR
from app.eyes import EYES
from app.ha_agent import MODE as AGENT_MODE, AgentReplies
from app import memory
from app.active_mode import ACTIVE, is_quiet
from app.pc_link import PC_LINK
from app.watch_mode import WATCH
from app.mic_test import MIC_TEST
from app.recent_mic import RECENT_MIC
from app.transcribe import make_english
from app.transcript_logger import TranscriptLogger

logger = logging.getLogger(__name__)

# The OpenAI Realtime API works in 24 kHz PCM16. The Voice PE firmware plays
# 24 kHz back and streams 16 kHz up. IMPORTANT: pipecat 0.0.97's websocket INPUT
# transport does NOT resample (only the OUTPUT transport does), and OpenAI
# Realtime's pcm16 input rate is hard-locked to 24000 (PCMAudioFormat.rate =
# Literal[24000]) — you cannot tell it the audio is 16 kHz. So the device's
# 16 kHz frames would be read 1.5x too fast / pitched up, garbling the whole
# transcript. The InputResampler below upsamples 16k->24k in the pipeline.
PIPELINE_SAMPLE_RATE = 24000


class SessionActivityTracker(FrameProcessor):
    """Processor that tracks session activity by monitoring audio frames."""
    
    def __init__(self, activity_callback, **kwargs):
        super().__init__(**kwargs)
        self.activity_callback = activity_callback
    
    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, StartFrame):
            logger.debug("🎬 SessionActivityTracker: Received StartFrame")
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)
            return
        elif isinstance(frame, EndFrame):
            logger.debug("🏁 SessionActivityTracker: Received EndFrame")
            await self.push_frame(frame, direction)
            return
        
        # Track activity on any audio frame
        if isinstance(frame, (InputAudioRawFrame, OutputAudioRawFrame)):
            if self.activity_callback:
                self.activity_callback()
            logger.debug(f"🎵 SessionActivityTracker: Processing {type(frame).__name__} ({len(frame.audio)} bytes)")
        
        # Pass frame through to next processor
        await self.push_frame(frame, direction)


class InputResampler(FrameProcessor):
    """Upsample incoming device mic audio to the OpenAI Realtime input rate.

    The Voice PE streams 16 kHz PCM16. pipecat 0.0.97's websocket input transport
    forwards those frames unchanged, and OpenAI Realtime reads pcm16 input at a
    fixed 24 kHz — so without this the audio is interpreted ~1.5x too fast,
    badly degrading transcription (e.g. first word dropped, words mangled). This
    sits right after transport.input() and resamples each InputAudioRawFrame to
    out_rate. Uses a streaming resampler so there are no per-chunk edge artifacts.
    """

    def __init__(self, out_rate: int = PIPELINE_SAMPLE_RATE, **kwargs):
        super().__init__(**kwargs)
        self._out_rate = out_rate
        self._resampler = create_stream_resampler()
        self._logged = False

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame) and frame.sample_rate != self._out_rate:
            if not frame.audio:
                return  # nothing to resample / forward; don't emit empty audio
            try:
                resampled = await self._resampler.resample(
                    frame.audio, frame.sample_rate, self._out_rate
                )
            except Exception as e:
                logger.warning(f"⚠️ input resample {frame.sample_rate}->{self._out_rate} failed: {e!r}")
                return  # drop rather than forward wrong-rate audio
            # The streaming resampler buffers internally and can return empty
            # bytes while priming or on a tiny chunk. OpenAI rejects an
            # input_audio_buffer.append with empty audio ("got empty bytes"), so
            # drop those frames — the samples stay buffered and come out next call.
            if not resampled:
                return
            if not self._logged:
                logger.info(
                    f"🎙️ Resampling device input {frame.sample_rate}Hz -> {self._out_rate}Hz for OpenAI"
                )
                self._logged = True
            frame = InputAudioRawFrame(
                audio=resampled,
                sample_rate=self._out_rate,
                num_channels=frame.num_channels,
            )
        await self.push_frame(frame, direction)


# The check at each wake (_check_openai_at_wake): how long OpenAI gets to answer a
# ping before the session is reconnected, and when the wake's report is logged (the
# device gives up on a turn after about 7 s without speech).
WAKE_PING_TIMEOUT_S = 1.5
WAKE_REPORT_S = 8.0


class ConnectionRecovery(FrameProcessor):
    """Auto-reconnect the OpenAI Realtime session when its WebSocket dies.

    pipecat 0.0.97's OpenAIRealtimeLLMService has NO reconnect logic: when the
    OpenAI WS drops (1011 keepalive ping timeout, 1001 going away on the 60-min
    cap, 1006, or any send/receive failure) it treats the send error as fatal and
    floods ErrorFrame — ~15/s, one per forwarded mic frame — forever. The single
    persistent session is then dead until the add-on restarts, so the device gets
    no answer to any further turn (observed live: a 1011 flood after which the
    next question got silence).

    This processor watches the ErrorFrames as they travel upstream to the task
    source, and on the first connection-death signature it:
      1. emits `idle` to the device so it unsticks (LED + mic reset), and
      2. calls service.reset_conversation() — the one PUBLIC method that does
         _disconnect() + _connect() + re-sends the session config (instructions,
         tools, turn detection) — to bring the session back IN PLACE. No pipeline
         rebuild: the running pipeline keeps the same service object, which is
         exactly the one reset_conversation reconnects.
    A guard + cooldown collapse the error flood into a single reconnect attempt,
    retrying at most every RECONNECT_COOLDOWN_S while the link stays down.
    """

    # Substrings that mark a dead/closed OpenAI websocket (vs an app-level error
    # like a tool failure, which we must NOT reconnect on). These appear on the
    # SEND-side flood ("Error sending client event: …"), so they're paired with
    # the "client event" check below to avoid reacting to a device disconnect.
    _DEATH_MARKERS = (
        "keepalive ping timeout",
        "going away",
        "no close frame",
        "ConnectionClosed",
        "connection is closed",
        "sent 1011",
        "sent 1001",
        "1006",
    )
    # Substrings that UNAMBIGUOUSLY mean OUR OpenAI session is gone and must be
    # reconnected, regardless of how the error surfaced. The 60-minute cap can
    # arrive as a proactive OpenAI *error event* (code='session_expired', "Your
    # session hit the maximum duration of 60 minutes.") with NO "client event"
    # send-flood and NO close-code marker — so the paired check above misses it
    # and the session stays dead until the add-on restarts. These markers force a
    # reconnect on their own. They can only come from OpenAI (not a device close),
    # so no "client event" guard is needed.
    _SESSION_DEAD_MARKERS = (
        "session_expired",
        "maximum duration",
    )
    RECONNECT_COOLDOWN_S = 5.0
    IDLE_UNSTICK_COOLDOWN_S = 2.0
    # Proactive refresh: reconnect BEFORE OpenAI's 60-min session cap, but only
    # while the house is genuinely quiet, so the cap practically never lands
    # mid-conversation (where it costs the user a turn).
    REFRESH_AGE_S = 55 * 60   # refresh once the session is this old
    REFRESH_QUIET_S = 60.0    # ... and no mic audio flowed for this long
    REFRESH_CHECK_S = 60.0    # poll cadence of the background check

    def __init__(self, openai_service, emit_idle=None, phase_emitter=None, **kwargs):
        super().__init__(**kwargs)
        self._service = openai_service
        self._emit_idle = emit_idle  # async callable(value:str), e.g. broadcast_phase
        # Preferred idle route: PhaseEmitter.force_idle() keeps the emitter's
        # phase state consistent AND suppresses the racing `thinking` from VAD
        # stop events still in flight (observed: a raw broadcast idle was
        # overridden 400 ms later and the device sat in `thinking` with an
        # open mic for 44 s). emit_idle stays as fallback wiring.
        self._phase_emitter = phase_emitter
        self._reconnecting = False
        self._last_attempt = 0.0
        self._last_idle_unstick = 0.0
        # Diagnostics: when the current OpenAI session connected, so we can log its
        # age at a drop (the 60-min cap shows up as ~3600 s) and the reconnect
        # duration (the brief gap the user hears).
        self._connected_at = time.monotonic()
        # Proactive-refresh state. This processor sits right behind
        # transport.input(), so every mic frame passes through it — the cheapest
        # possible "is anyone interacting?" signal (the device only streams the
        # mic during an active turn or the follow-up window).
        self._last_input_audio = time.monotonic()
        self._refresh_task = None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if self._refresh_task is None:
            self._refresh_task = asyncio.create_task(self._proactive_refresh_loop())
        if isinstance(frame, InputAudioRawFrame):
            # Only kept for the proactive-refresh "is anyone interacting?" check.
            # (Stale-audio clearing is now done at the cut-off source — the device
            # sends {"type":"flush"} when a follow-up window times out — not
            # reactively on mic-resume, which disturbed the VAD and caused garbage.)
            self._last_input_audio = time.monotonic()
        if isinstance(frame, ErrorFrame) and not self._reconnecting:
            msg = str(getattr(frame, "error", "") or "")
            # Two reconnect triggers:
            #  (a) the OpenAI send-side flood ("Error sending client event: …" +
            #      a close-code marker) — OUR WS died mid-send. We require the
            #      "client event" signature so a normal DEVICE-side disconnect
            #      (also 1011/ConnectionClosed, but the device went away) does NOT
            #      trigger an OpenAI reconnect.
            #  (b) an unambiguous OpenAI session-dead error event (session_expired
            #      / "maximum duration") — this is the 60-min cap surfacing as a
            #      proactive error event with NO send-flood, so (a) misses it.
            #      It can only come from OpenAI, so it needs no "client event" guard.
            send_flood = "client event" in msg and any(m in msg for m in self._DEATH_MARKERS)
            session_dead = any(m in msg for m in self._SESSION_DEAD_MARKERS)
            # (c) the OpenAI READ side died or ended (network drop / silent
            #     server close). pipecat produces no ErrorFrame for these at
            #     all — SafeRealtimeLLMService wraps the receive loop and
            #     reports them with this message. Without it the session sat
            #     deaf for hours until the next utterance hit the dead socket.
            reader_dead = "realtime receive loop" in msg
            if send_flood or session_dead or reader_dead:
                now = time.monotonic()
                if now - self._last_attempt >= self.RECONNECT_COOLDOWN_S:
                    self._reconnecting = True
                    self._last_attempt = now
                    asyncio.create_task(self._recover(msg))
            else:
                # Non-connection-death error that ENDS a turn without a reply:
                # most importantly an OpenAI rate-limit ("Rate limit reached …"),
                # but also any other transient response.create failure. No bot
                # speech was produced, so PhaseEmitter never fires
                # BotStopped→idle; the device is left stuck in `thinking`
                # (LED keeps blinking) with no device-side watchdog to recover.
                # Emit one `idle` to unstick it so the user can just try again.
                # Guarded by a short cooldown so a rare flood collapses to one.
                now = time.monotonic()
                if now - self._last_idle_unstick >= self.IDLE_UNSTICK_COOLDOWN_S:
                    self._last_idle_unstick = now
                    asyncio.create_task(self._unstick_idle(msg))
        await self.push_frame(frame, direction)

    async def _recover(self, reason: str):
        t0 = time.monotonic()
        age_s = t0 - self._connected_at
        try:
            logger.warning(
                f"🔌 OpenAI Realtime connection lost after {age_s:.0f}s "
                f"({reason[:90]}) — reconnecting…"
            )
            # Unstick the device first, regardless of how the reconnect goes.
            try:
                await self._go_idle(f"reconnect: {reason[:60]}")
            except Exception as e:
                logger.warning(f"⚠️ could not emit idle during recovery: {e!r}")
            reset = getattr(self._service, "reset_conversation", None)
            if reset is None:
                logger.error("❌ service has no reset_conversation(); cannot reconnect in place")
                return
            await reset()
            self._connected_at = time.monotonic()
            logger.info(
                f"✅ OpenAI Realtime session reconnected in {self._connected_at - t0:.1f}s "
                f"(gap the user may have heard)"
            )
        except Exception as e:
            logger.error(f"❌ OpenAI reconnect attempt failed: {e!r}")
        finally:
            self._reconnecting = False

    async def _proactive_refresh_loop(self):
        """Refresh the OpenAI session BEFORE the 60-min cap, during real idle.

        The cap reconnect is recoverable (~3 s), but when it lands
        mid-conversation that turn hiccups. Refreshing proactively while
        nothing is happening means users practically never meet the cap.
        "Quiet" is double-checked: no assistant response in flight AND no mic
        audio for REFRESH_QUIET_S — so it can never fire during a turn, a
        reply, or an open follow-up window.
        """
        while True:
            try:
                await asyncio.sleep(self.REFRESH_CHECK_S)
                if self._reconnecting:
                    continue
                now = time.monotonic()
                age = now - self._connected_at
                quiet = now - self._last_input_audio
                busy = getattr(self._service, "_current_assistant_response", None) is not None
                if (age >= self.REFRESH_AGE_S and quiet >= self.REFRESH_QUIET_S
                        and not busy and now - self._last_attempt >= self.RECONNECT_COOLDOWN_S):
                    self._reconnecting = True
                    self._last_attempt = now
                    logger.info(
                        f"🔄 proactive session refresh (session {age/60:.0f} min old, "
                        f"quiet for {quiet:.0f}s) — staying ahead of the 60-min cap"
                    )
                    await self._recover("proactive refresh before the 60-min session cap")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"⚠️ proactive refresh loop error: {e!r}")

    async def _go_idle(self, reason: str) -> None:
        """Put the device in idle for a dead turn — via PhaseEmitter when wired."""
        if self._phase_emitter is not None:
            await self._phase_emitter.force_idle(reason)
        elif self._emit_idle is not None:
            await self._emit_idle("idle")

    async def _unstick_idle(self, reason: str):
        """Emit `idle` to the device after a turn-ending error (e.g. rate limit).

        The session is still alive (no reconnect needed) — we just nudge the
        device out of its stuck `thinking` blink so the user can retry.
        """
        try:
            # Only a turn stuck in `thinking` needs unsticking. An error while the
            # device is still listening doesn't end the turn: e.g. the wake's
            # interruption makes the ElevenLabs voice close its context on a
            # connection that died overnight, which errors (and the voice
            # reconnects on its next reply). Going idle then cut the user off
            # mid-request (2026-10-18 12:29).
            await asyncio.sleep(0.3)   # the error can land a moment before the phase flips
            phase = getattr(self._phase_emitter, "_current", None)
            if self._phase_emitter is not None and phase != "thinking":
                logger.info(f"⚠️ error while {phase or 'idle'}, turn left running ({reason[:90]})")
                return
            logger.warning(f"⚠️ turn ended on error, emitting idle to unstick device ({reason[:90]})")
            await self._go_idle(f"turn ended on error: {reason[:60]}")
        except Exception as e:
            logger.warning(f"⚠️ could not emit idle after turn-ending error: {e!r}")


_FILLERS = {"hmm", "hm", "hmmm", "mm", "mmm", "mhm", "uh", "um", "uhm", "umm", "er", "erm", "ehm", "ah", "eh", "oh", "huh"}


def _is_filler(text: str) -> bool:
    """Only a hesitation sound or two ("Hmm.", "uh, um"), nothing said."""
    words = re.findall(r"[^\W\d_]+", text.lower())
    return 0 < len(words) <= 3 and all(w in _FILLERS for w in words)


class WebSocketHandler:
    """Handles WebSocket transport initialization, pipeline building, and event management."""
    
    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8080,
        session_manager: Optional[SessionManager] = None,
        audio_recording_service: Optional[AudioRecordingService] = None,
        follow_up_ms: int = 0,
        follow_up_open_delay_ms: int = 700,
        wake_open_delay_ms: int = 700,
        playback_prebuffer_ms: int = 0,
    ):
        """
        Initialize WebSocket handler.

        Args:
            host: Host address to bind to
            port: Port to listen on
            session_manager: Session manager instance
            audio_recording_service: Audio recording service instance
            follow_up_ms: How long (ms) the device should keep the mic open
                after a reply so the user can answer without a wake word. Sent to
                the device in the `hello` handshake. 0 = turn-based (no window).
            follow_up_open_delay_ms: How long (ms) the device waits after a reply
                finishes before opening that follow-up mic (bridges the speaker
                hardware tail). Sent in the `hello` handshake.
            wake_open_delay_ms: How long (ms) the device waits after the wake
                chime before opening the mic, so the chime's hardware tail can't
                leak into the fresh mic as a ghost turn. Sent in `hello`.
        """
        self.host = host
        self.port = port
        self.session_manager = session_manager
        self.audio_recording_service = audio_recording_service
        self.follow_up_ms = max(0, int(follow_up_ms))
        self.follow_up_open_delay_ms = max(0, int(follow_up_open_delay_ms))
        self.wake_open_delay_ms = max(0, int(wake_open_delay_ms))
        self.playback_prebuffer_ms = max(0, int(playback_prebuffer_ms))

        self.transport: Optional[WebsocketServerTransport] = None
        self.pipeline: Optional[Pipeline] = None
        self.runner: Optional[PipelineRunner] = None
        self.current_task: Optional[PipelineTask] = None
        # The serializer instance the transport reads through. Kept so
        # build_pipeline can wire its device-interrupt callback to the OpenAI
        # service.
        self._serializer: Optional[RawAudioSerializer] = None
        # Connected device websockets, used to push va_client control/phase
        # messages as TEXT frames (the audio path uses the binary serializer).
        self._websockets: set = set()
    
    def create_transport(self) -> WebsocketServerTransport:
        """
        Create and initialize WebSocket transport.
        
        Returns:
            WebsocketServerTransport instance
        """
        logger.info("Initializing WebSocket transport...")
        
        # Use RawAudioSerializer for binary PCM audio. It tags incoming frames
        # with the device mic rate (16 kHz for Voice PE); the transport
        # resamples in/out to the 24 kHz pipeline rate below.
        serializer = RawAudioSerializer()
        self._serializer = serializer

        # Create WebsocketServerTransport with WebsocketServerParams
        # The transport will start its own server automatically
        self.transport = WebsocketServerTransport(
            host=self.host,
            port=self.port,
            params=WebsocketServerParams(
                serializer=serializer,
                audio_in_enabled=True,
                audio_out_enabled=True,
                audio_in_sample_rate=PIPELINE_SAMPLE_RATE,
                audio_out_sample_rate=PIPELINE_SAMPLE_RATE,
            )
        )
        
        self._lock(self.transport)

        logger.info(f"✅ WebSocket transport created - will listen on ws://{self.host}:{self.port}/")
        return self.transport

    @staticmethod
    def _lock(transport: WebsocketServerTransport) -> None:
        """Only Espen's voice device may use the voice link (door.py). Checked before pipecat sees
        the connection, because pipecat drops the device it has for any new one."""
        voice_input = transport.input()
        answer = voice_input._client_handler

        async def locked(websocket):
            address = (websocket.remote_address or ("?",))[0]
            if not await DOOR.voice_allowed(address):
                await websocket.close(1008, "not let in")
                return
            await answer(websocket)

        voice_input._client_handler = locked
    
    def build_pipeline(
        self,
        transport: WebsocketServerTransport,
        openai_service: OpenAIRealtimeLLMService,
        client_id: str,
        activity_callback: Optional[Callable[[], None]] = None
    ) -> tuple[Pipeline, PipelineRunner, PipelineTask]:
        """
        Build pipeline for a WebSocket transport connection.
        
        Args:
            transport: The WebSocket transport instance
            openai_service: The OpenAI service instance
            client_id: Unique identifier for the client device
            activity_callback: Optional callback for session activity tracking
            
        Returns:
            Tuple of (Pipeline, PipelineRunner, PipelineTask)
        """
        logger.info(f"🔗 Building pipeline for client: {client_id}")
        
        if openai_service is None:
            raise RuntimeError("OpenAI service must be created before building pipeline")
        
        logger.info(f"🔗 Building pipeline with WebSocket transport and OpenAI service: {type(openai_service).__name__}")
        
        # Create activity trackers
        input_activity_tracker = SessionActivityTracker(
            activity_callback=activity_callback or (lambda: None)
        )
        output_activity_tracker = SessionActivityTracker(
            activity_callback=activity_callback or (lambda: None)
        )
        
        # Create context aggregator with cached context if available
        context_aggregator = None
        context_initializer = None
        if self.session_manager:
            context_aggregator = self.session_manager.create_context_aggregator(client_id)
            context_initializer = self.session_manager.create_context_initializer(client_id, context_aggregator)
        
        # Build pipeline components. InputResampler runs FIRST (right after the
        # transport) so every later stage — VAD, context aggregator, OpenAI
        # service — sees correctly-rated 24 kHz audio instead of the device's
        # raw 16 kHz (which OpenAI would otherwise read 1.5x too fast).
        # Built early so ConnectionRecovery can route its unstick/reconnect
        # idle through PhaseEmitter.force_idle() (consistent phase state +
        # racing-`thinking` suppression); it is APPENDED near the end of the
        # pipeline below, before transport.output().
        # With the timed follow-up window off, open the mic again only after
        # replies that end with a question (firmware's request_follow_up path).
        phase_emitter = PhaseEmitter(
            send_phase=self.broadcast_phase,
            request_follow_up=self.broadcast_request_follow_up if self.follow_up_ms == 0 else None,
        )

        recovery = ConnectionRecovery(openai_service=openai_service, emit_idle=self.broadcast_phase,
                                      phase_emitter=phase_emitter)
        pipeline_components = [
            transport.input(),
            # Watch for OpenAI connection-death ErrorFrames (they travel upstream
            # to the task source, so place this upstream of the service) and
            # reconnect in place. Without it a 1011/1001 drop bricks the session.
            recovery,
            InputResampler(out_rate=PIPELINE_SAMPLE_RATE),
            input_activity_tracker,
        ]
        
        # Add input audio recorder to capture ONLY InputAudioRawFrame
        input_recorder = self.audio_recording_service.get_input_recorder() if self.audio_recording_service else None
        if input_recorder:
            pipeline_components.append(input_recorder)
        
        # Continue with rest of pipeline, with transcript-logging taps. The
        # assistant reply text (TTSTextFrame) flows DOWNSTREAM out of the LLM
        # while the user's TranscriptionFrame is pushed UPSTREAM (so the user
        # aggregator can consume it) — opposite directions, so they need taps on
        # opposite sides of the service (see transcript_logger.py): "user" before
        # the LLM, "assistant" after it.
        # Second persona: an ElevenLabs voice speaks the realtime model's text.
        # Only in the pipeline when it is configured; the gate keeps it silent
        # while the main persona (the realtime model's own voice) is active. It
        # must sit BEFORE the assistant context aggregator, which consumes the
        # text frames.
        tts_components = []
        tts_service = None
        # Optional: a Home Assistant agent answers for the second persona (ha_agent.py).
        agent_replies = AgentReplies() if PERSONA.second_available and AGENT_MODE.configured else None
        # Her agent, or (while its switch is on) her direct brain with the agent as fallback
        # (claude_brain.py).
        ha_agent = Brains() if agent_replies else None
        agent_components = [agent_replies] if agent_replies else []
        tag_components = []
        if PERSONA.second_available:
            tag_components = [AvatarTags(lambda value: ACTIVE.tag_action(value) or body_tag_action(value),
                                         on_silent_reply=lambda: phase_emitter.force_idle("reply was only tags"))]
            from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
            from app.elevenlabs_tts import SafeElevenLabsTTSService
            tts_service = SafeElevenLabsTTSService(
                api_key=PERSONA.elevenlabs_api_key,
                voice_id=PERSONA.elevenlabs_voice_id,
                model=PERSONA.elevenlabs_model,
                sample_rate=24000,
                params=ElevenLabsTTSService.InputParams(
                    stability=PERSONA.stability,
                    style=PERSONA.style,
                    speed=PERSONA.speed,
                ),
            )
            tts_components = [TtsGate(), tts_service]
            logger.info(f"👥 Second persona '{PERSONA.second_name}' available (ElevenLabs {PERSONA.elevenlabs_model})")

        assistant_tap = TranscriptLogger(
            capture="assistant",
            on_assistant_reply=phase_emitter.note_assistant_reply,
            on_response_start=phase_emitter.note_response_start,
            on_response_end=phase_emitter.note_response_end,
        )
        if context_aggregator:
            pipeline_components.extend([
                context_aggregator.user(),
                TranscriptLogger(capture="user", on_user_transcript=self._dispatch_user_transcript),
                openai_service,
                *agent_components,
                *tag_components,
                assistant_tap,
                *tts_components,
                context_aggregator.assistant(),
            ])
        else:
            pipeline_components.extend([
                TranscriptLogger(capture="user", on_user_transcript=self._dispatch_user_transcript),
                openai_service,
                *agent_components,
                *tag_components,
                assistant_tap,
                *tts_components,
            ])

        pipeline_components.append(output_activity_tracker)

        # Emit va_client phase messages (listening/thinking/replying/idle) to
        # the device, derived from Pipecat speaking frames as they pass
        # downstream. Placed before transport.output() so it sees both the
        # user (UserStarted/Stopped) and bot (BotStarted/Stopped) frames.
        # (Constructed above, before ConnectionRecovery.)
        pipeline_components.append(phase_emitter)

        # Add output audio recorder to capture ONLY OutputAudioRawFrame
        output_recorder = self.audio_recording_service.get_output_recorder() if self.audio_recording_service else None
        if output_recorder:
            pipeline_components.append(output_recorder)

        # Loudness of the reply audio for the avatar page (no-op without viewers).
        pipeline_components.append(AvatarTap())

        output = transport.output()
        if hasattr(output, "_write_audio_sleep") and isinstance(self._serializer, RawAudioSerializer):
            self._serializer.skip_wait_when_dropped(output)
        else:
            logger.warning("⚠️ can't skip the wait for dropped audio (pipecat changed?): "
                           "an interrupted reply's rest may still play")
        pipeline_components.append(output)

        # Add context initializer if we have cached messages
        if context_initializer:
            pipeline_components.append(context_initializer)
        
        pipeline = Pipeline(pipeline_components)
        logger.info("✅ Pipeline created for WebSocket connection")
        
        # Audio recording is handled by AudioFrameRecorder processors in the pipeline
        if self.audio_recording_service:
            logger.info("🎙️ Audio recording enabled - will record input and output audio")
        
        # Create pipeline runner and task
        # Disable idle timeout - server should always stay ready for connections
        runner = PipelineRunner()
        task = PipelineTask(pipeline, idle_timeout_secs=None, cancel_on_idle_timeout=False)
        
        # Start pipeline in background
        asyncio.create_task(runner.run(task))
        logger.info("✅ Pipeline started for WebSocket connection")
        logger.info("✅ Pipeline initialized successfully")

        # Wire the device "stop" interrupt. The serializer calls this when it
        # sees {"type":"interrupt"} from the device.
        #
        # The DEVICE stops playback AUTHORITATIVELY: on "stop" its firmware
        # flushes the PSRAM queue and drops all further incoming TTS
        # (suppress_incoming_audio_) until the next turn boundary. So the backend
        # does NOT need to clear its own output here — the user already hears
        # silence. The backend's only job is to stop OpenAI generating MORE
        # tokens: a plain response.cancel, and ONLY while a response is actually
        # active (avoids the noisy response_cancel_not_active in the common
        # already-burst-finished case).
        #
        # We deliberately do NOT queue an InterruptionTaskFrame anymore. It made
        # pipecat run _handle_interruption → _truncate_current_audio_response(),
        # which tells OpenAI to truncate the assistant audio at the *playback*
        # position. But OpenAI bursts the reply faster than real-time, so that
        # position overshoots the audio that actually exists and OpenAI rejects
        # the truncate with invalid_request_error ("Audio content of N ms is
        # already shorter than M ms"). That error left the realtime session in a
        # broken state where the user's VERY NEXT turn got NO response — the
        # recurring "say stop, then immediately ask again → silence" bug. Since
        # the device already silenced playback, dropping the truncate costs us
        # nothing and keeps the next turn alive. (The backend still drains its
        # already-buffered output to the device, which the device discards —
        # minor wasted bandwidth, tracked as roadmap #3; no extra tokens because
        # response.cancel stops further generation.)
        # FOLLOW-UP-WINDOW STOP (the "stop heard as a question" bug). During the
        # post-reply follow-up window the device mic is OPEN and streaming, so by
        # the time the device's local wake-word detects "stop" and sends us the
        # interrupt, the stop word's audio is ALREADY in OpenAI's input buffer.
        # Left alone, the server VAD commits it as a user turn and — with
        # create_response=true — the model literally ANSWERS the word "stop"
        # ("Ik hou me stil…"). The device's local detection must therefore be
        # authoritative on the cloud side too, in two layers:
        #   1) input_audio_buffer.clear discards the not-yet-committed stop-word
        #      audio (the device closed its own mic gate in the same instant),
        #      so in the common case no turn is created at all;
        #   2) if the server VAD committed BEFORE our clear landed (tight race),
        #      OpenAI creates a response moments later anyway — so any assistant
        #      conversation item that appears within INTERRUPT_KILL_WINDOW_S of
        #      a device interrupt is cancelled on arrival (handler below). A
        #      legitimate next turn cannot fall inside that window: after a stop
        #      the mic is closed, and a fresh wake-word turn needs the chime +
        #      speech + VAD end-of-turn (> 2 s) before a response is created.
        _interrupt_kill_until = {"t": 0.0}
        INTERRUPT_KILL_WINDOW_S = 1.5
        # A device "stop" must cancel the NEXT assistant response too, not only
        # the one currently playing. After a stop, the only responses OpenAI can
        # still produce before the user speaks again are unwanted:
        #   - the cancelled reply's already-generated tail;
        #   - a slow tool's answer (web search ~2-4 s) the user stopped mid-run,
        #     created on the tool result OUTSIDE the 1.5 s time-window;
        #   - most common: OpenAI's STT hearing the user's spoken "stop" as a
        #     turn and the model REPLYING to it ("Okay, I'll stop"), which lands
        #     ~1.8 s later — just outside 1.5 s (observed 2026-06-14 22:51: the
        #     device flashed red but a fresh "I'll be quiet" reply played, so the
        #     user had to say stop twice).
        # The time-window alone misses the >1.5 s cases. This flag, armed on
        # EVERY device interrupt, makes _kill_racing_response cancel that one
        # next response regardless of timing. It is consumed when used and
        # cleared at the next genuine turn boundary (real speech via
        # on_real_speech, and {"type":"wake"}) — and a legitimate next turn needs
        # the user to actually speak — so it can never cancel a real turn.
        _kill_next_response = {"v": False}
        # Set while an announcement (see _announce) is being spoken, so the
        # interrupt / late-audio kill machinery doesn't cancel it.
        _announcing = {"v": False}
        # The HA agent's answer in progress (ha_agent.py), so a stop or a newer turn can drop
        # it, and what it was asked ("text"), until its answer has been spoken.
        _agent_task = {"t": None, "text": "", "reply": None}
        # When the device last woke (for dropping wake-word scraps, see _on_user_transcript).
        _last_wake = {"t": 0.0}
        # When the realtime session's last transcript came (see _on_realtime_transcript).
        _last_transcript = {"t": 0.0}

        async def _on_device_interrupt():
            AVATAR.send({"type": "interrupt"})
            if _agent_task["t"] is not None:
                _agent_task["t"].cancel()
            if agent_replies is not None:
                agent_replies.cancel_speaking()   # a reply still being written: no more of it
            # The device closed its mic; speech reported before the next wake is late audio.
            phase_emitter.note_device_mic_closed()
            _interrupt_kill_until["t"] = time.monotonic() + INTERRUPT_KILL_WINDOW_S
            # Arm the next-response kill on EVERY stop (see the flag comment):
            # the 1.5 s time-window alone misses responses that land later —
            # OpenAI replying to the spoken "stop", or a slow tool's answer.
            _kill_next_response["v"] = True
            # Her reply is over: no more of it, and no follow-up chime for its question.
            await phase_emitter.stopped_by_user()
            try:
                await openai_service.send_client_event(openai_rt_events.InputAudioBufferClearEvent())
                logger.info("🛑 device interrupt → input_audio_buffer.clear sent (drop in-flight user audio)")
            except Exception as e:
                logger.info(f"🛑 device interrupt → input_audio_buffer.clear no-op ({e!r})")
            try:
                if getattr(openai_service, "_current_assistant_response", None) is not None:
                    await openai_service.send_client_event(openai_rt_events.ResponseCancelEvent())
                    logger.info("🛑 device interrupt → response.cancel sent (response was still active)")
                else:
                    logger.info("🛑 device interrupt → no active response to cancel (device already silenced)")
            except Exception as e:
                logger.info(f"🛑 device interrupt → response.cancel no-op ({e!r})")

        @openai_service.event_handler("on_conversation_item_created")
        async def _kill_racing_response(service, item_id, item):
            # The reply to an announcement is wanted, whatever came before it.
            if _announcing["v"]:
                if getattr(item, "role", None) == "assistant":
                    _announcing["v"] = False
                return
            # Late audio after the device closed its mic: cancel whatever the
            # model makes of it, a spoken reply or a tool call alike.
            if STALE_AUDIO.active and (
                getattr(item, "role", None) == "assistant"
                or getattr(item, "type", None) == "function_call"
            ):
                try:
                    await openai_service.send_client_event(openai_rt_events.ResponseCancelEvent())
                    logger.info("🛑 response to late audio → response.cancel")
                except Exception as e:
                    logger.info(f"🛑 late-audio response cancel no-op ({e!r})")
                return
            # Pipecat fires this for every conversation.item.added; only an
            # ASSISTANT item right after a device interrupt is the racing
            # response to the stop word the user just cancelled.
            if getattr(item, "role", None) != "assistant":
                return
            within_window = time.monotonic() < _interrupt_kill_until["t"]
            kill_armed = _kill_next_response["v"]
            if not within_window and not kill_armed:
                return
            # Consume the flag: this assistant item is the unwanted response the
            # user's stop pre-empted — a stop-acknowledgement ("Okay, I'll stop"),
            # a stopped tool's answer, or the cancelled reply's tail.
            _kill_next_response["v"] = False
            if time.monotonic() - _dangling["armed_at"] < INTERRUPT_KILL_WINDOW_S + 0.5:
                _dangling["cancelled_at"] = time.monotonic()
            try:
                await openai_service.send_client_event(openai_rt_events.ResponseCancelEvent())
                logger.info(
                    "🛑 response raced in right after a device interrupt → "
                    "response.cancel (post-stop)"
                )
            except Exception as e:
                logger.info(f"🛑 post-interrupt racing-response cancel no-op ({e!r})")

        async def _on_device_session_start():
            # va_client sends {"type":"start"} once per WebSocket CONNECTION
            # (on connect) — NOT per wake. A reconnect mid-utterance (wifi
            # blip, backend restart with session reuse) can leave half an
            # utterance in OpenAI's input buffer; start every (re)connection
            # with a clean one. The per-WAKE/follow-up stale-buffer case is
            # covered by the device's {"type":"flush"} on follow-up timeout.
            try:
                await openai_service.send_client_event(openai_rt_events.InputAudioBufferClearEvent())
                logger.info("🎬 device (re)connected → input_audio_buffer.clear (clean start)")
            except Exception as e:
                logger.debug(f"🎬 connect-time input clear no-op ({e!r})")

        async def _on_device_mic_flush():
            # The device sends {"type":"flush"} when a follow-up window times out
            # mid-stream. Drop any uncommitted partial utterance NOW, at the
            # cut-off, so a later wake can't "complete" it into a stale answer.
            # This replaced the reactive clear-on-mic-resume, which fired on
            # every wake and disturbed the server VAD → spurious garbage commits.
            # Also a turn boundary for the dangling-VAD guard: the follow-up
            # closed without speech, so any later server-VAD stop is dangling.
            phase_emitter.note_wake()
            phase_emitter.note_device_mic_closed()
            try:
                await openai_service.send_client_event(openai_rt_events.InputAudioBufferClearEvent())
                logger.info("🧽 follow-up cut-off → input_audio_buffer.clear (drop partial utterance)")
            except Exception as e:
                logger.debug(f"🧽 mic-flush input clear no-op ({e!r})")

        async def _check_openai_at_wake():
            """Make sure OpenAI is really listening, then report how the wake went.

            The user's audio is held back while the OpenAI socket is pinged; no answer
            within WAKE_PING_TIMEOUT_S means it has stalled, so the session is
            reconnected (without touching the device, whose mic stays open) and the
            held audio sent after. WAKE_REPORT_S later one line says what happened:
            the ping, how much mic audio came in from the device and how loud, how
            much went on to OpenAI, and whether (and when) OpenAI heard speech.
            """
            woke = time.monotonic()
            self._serializer.take_mic_stats()
            openai_service.heard_at = None
            sent_before = openai_service.audio_sent_bytes
            openai_service.hold_audio()
            rtt, reconnected = None, ""
            try:   # the held audio always goes on, whatever happens here
                rtt = await openai_service.ping_rtt(WAKE_PING_TIMEOUT_S)
                if rtt is None and not recovery._reconnecting:
                    logger.warning("🩺 OpenAI didn't answer a ping at wake → reconnecting now (the user's audio is held)")
                    recovery._reconnecting = True
                    t0 = time.monotonic()
                    try:
                        await openai_service.reset_conversation()
                        recovery._connected_at = time.monotonic()
                        for _ in range(30):   # until the new session is ready for audio
                            if getattr(openai_service, "_api_session_ready", False):
                                break
                            await asyncio.sleep(0.1)
                        reconnected = f", reconnected in {time.monotonic() - t0:.1f}s"
                    except Exception as e:
                        reconnected = f", reconnect failed ({e!r})"
                    finally:
                        recovery._reconnecting = False
            finally:
                await openai_service.release_audio()
            await asyncio.sleep(max(0.0, WAKE_REPORT_S - (time.monotonic() - woke)))
            mic_s, peak = self._serializer.take_mic_stats()
            sent_s = (openai_service.audio_sent_bytes - sent_before) / 2 / PIPELINE_SAMPLE_RATE
            heard = openai_service.heard_at
            heard_txt = f"heard speech after {heard - woke:.1f}s" if heard and heard >= woke else "heard NO speech"
            ping_txt = f"{rtt * 1000:.0f} ms" if rtt is not None else "no answer"
            logger.info(f"🩺 wake: OpenAI ping {ping_txt}{reconnected}; mic in {mic_s:.1f}s "
                        f"(loudest {peak:.0%}), sent to OpenAI {sent_s:.1f}s; OpenAI {heard_txt}")

        async def _on_device_wake():
            asyncio.create_task(_check_openai_at_wake())
            AVATAR.send({"type": "wake"})
            if agent_replies is not None:
                asyncio.create_task(_sync_agent_mode())
            if tts_service is not None:
                asyncio.create_task(tts_service.ensure_connected())
            # va_client sends {"type":"wake"} on every wake (start_session). Mark
            # the turn boundary for the dangling-VAD guard (A): until the user
            # actually speaks, a server-VAD end-of-turn is a stale pre-wake
            # segment closing late → suppress its thinking + cancel its garbage
            # response (handled in PhaseEmitter via the kill-window callbacks).
            phase_emitter.note_wake()
            phase_emitter.note_device_mic_opened()
            _last_wake["t"] = time.monotonic()
            PC_LINK.note_he_spoke(_last_wake["t"])
            _announcing["v"] = False
            # Woken over a reply (or while one was being worked out): the user's turn now.
            if await phase_emitter.barge_in() and agent_replies is not None:
                agent_replies.cancel_speaking()   # and a reply still being written stops there
            # New turn boundary: drop any pending post-tool kill so it can't
            # leak onto this fresh turn's response.
            _kill_next_response["v"] = False

        # Wire the dangling-VAD guard's kill-window into the PhaseEmitter. It
        # reuses the SAME _interrupt_kill_until + _kill_racing_response machinery
        # as the device stop: on a dangling stop, arm it so the auto-created
        # garbage response is cancelled; on a real UserStartedSpeaking, clear it
        # so a genuine new turn's response is never cancelled.
        def _clear_kill_window():
            # Real user speech = a genuine new turn — disarm BOTH the time
            # window and the post-tool flag so neither can cancel it.
            _interrupt_kill_until["t"] = 0.0
            _kill_next_response["v"] = False

        async def _on_stale_speech():
            # Drop the late audio before the VAD can commit it as a turn.
            await openai_service.send_client_event(openai_rt_events.InputAudioBufferClearEvent())
            logger.info("🧽 late audio → input_audio_buffer.clear")

        phase_emitter.set_stale_speech_handler(_on_stale_speech)

        async def _say_unprompted(prompt: str, wait_s: int, agent_text: str, images: list[bytes] | None = None,
                                  kind: str = "unprompted", only_her: bool = False) -> str:
            """Have the assistant speak up out loud without being asked. Waits up to
            `wait_s` seconds for a conversation in progress to finish, else gives up
            ("busy").

            Whoever gives her replies says it, so she's the same persona as always:
            the realtime model gets `prompt` (a system message); a Home Assistant
            agent answering for the second persona (ha_agent.py), which holds her
            own character, gets `agent_text` as a turn marked as not said by the user.
            images: pictures shown to her with agent_text; only her direct brain sees
            them, so with images it's her agent's way or nothing ("not her").
            kind: for her chat log. only_her: never the realtime model (watch_mode.py).
            Returns "ok…", "quiet" (she chose to say nothing), "busy", or what went wrong.
            """
            if not self._websockets:
                return "no device connected"
            if MIC_TEST.recording:
                return "busy"
            for _ in range(wait_s):
                if phase_emitter._current in (None, "idle"):
                    break
                await asyncio.sleep(1)
            if phase_emitter._current not in (None, "idle"):
                return "busy"
            if ha_agent is not None:
                await _sync_agent_mode()   # its switch may have changed since the last wake
            if (images or only_her) and not AGENT_MODE.active:
                return "not her"
            if AGENT_MODE.active:
                try:
                    reply = await ha_agent.ask(agent_text, avatar_instructions(for_agent=True), _situation(),
                                               kind=kind, images=images)
                except Exception as e:
                    logger.warning(f"🧠 the agent couldn't speak up: {e!r}")
                    return "agent failed"
                if not reply:
                    return "the agent had nothing to say"
                if is_quiet(reply):
                    return "quiet"
                if phase_emitter._current not in (None, "idle"):   # someone started talking meanwhile
                    return "busy"
                phase_emitter.note_device_mic_closed()
                await self.broadcast_phase("listening")
                await self.broadcast_phase("replying")
                await agent_replies.speak(reply)
                return "ok (her agent)"
            _announcing["v"] = True
            if agent_replies is not None:
                agent_replies.let_realtime_reply()
            # Nobody woke the device, so speech the VAD reports now isn't a request.
            phase_emitter.note_device_mic_closed()
            # The device drops incoming audio after a stop until it sees
            # `listening`; `replying` right after gates its mic again.
            await self.broadcast_phase("listening")
            await self.broadcast_phase("replying")
            item = openai_rt_events.ConversationItem(
                type="message",
                role="system",
                content=[openai_rt_events.ItemContent(
                    type="input_text",
                    text=prompt,
                )],
            )
            await openai_service.send_client_event(openai_rt_events.ConversationItemCreateEvent(item=item))
            # The persona's own output: pipecat's ResponseProperties defaults to
            # spoken audio, which for the second persona (text, voiced by
            # ElevenLabs) meant the realtime voice and hers speaking at once.
            await openai_service.send_client_event(openai_rt_events.ResponseCreateEvent(
                response=openai_rt_events.ResponseProperties(
                    output_modalities=list(openai_service._session_properties.output_modalities or ["audio"]),
                    tool_choice="none",
                )
            ))
            return "ok"

        async def _announce(message: str) -> str:
            """Have the assistant say `message` out loud, unprompted, in its own
            voice and words (e.g. "the washing machine is done"). Waits up to a
            minute for a conversation in progress to finish."""
            result = await _say_unprompted(
                "Home Assistant notification. Nobody spoke to you; announce this "
                "to Espen now, unprompted, in one or two short sentences, in "
                f"character. Don't ask a question. Notification: {message}",
                wait_s=60,
                agent_text=f"(Not said by the user: a Home Assistant notification to tell Espen about now.) {message}",
            )
            if result.startswith("ok"):
                logger.info(f"📣 announcement: {message[:120]}")
            return result

        self.announce = _announce

        async def _show_photo(jpeg: bytes, note: str) -> str:
            """Espen sent her a photo from the camera page (cameras.py): she reacts to it now."""
            if ha_agent is None or not await DIRECT.wanted():
                return "direct brain off"
            typed = f', and typed: "{note}"' if note else ""
            return await _say_unprompted(
                "", wait_s=20, images=[jpeg],
                agent_text=(f"(Not said by the user: Espen just showed you a photo from his phone camera{typed}. "
                            "The photo is in front of you; react to it.)"))

        CAMERAS.on_photo = _show_photo

        async def _chat_ask(text: str, *, where: str, aside: str, photos: list[bytes], on_text, eyes: bool) -> str:
            """Espen wrote to her on the chat page (chat.py): her turn like any other, but her
            answer goes to the page. Nothing here needs the Voice PE or the realtime session."""
            return await ha_agent.ask(text, avatar_instructions(for_agent=True), _situation(), kind="typed",
                                      aside=aside, where=where, on_text=on_text, images=photos or None, eyes=eyes)

        if ha_agent is not None:
            CHAT.connect(_chat_ask, lambda: ReplyTags(lambda value: ACTIVE.tag_action(value) or body_tag_action(value)))

        async def _watch_remark(text: str) -> str:
            """Watching a film together (watch_mode.py): a moment she may remark on. Only if
            she's free right now; the film's pictures and notes come with her turn."""
            if ha_agent is None or not await DIRECT.wanted():
                return "direct brain off"
            return await _say_unprompted("", wait_s=0, agent_text=text, kind="watch", only_her=True)

        WATCH.on_remark = _watch_remark

        async def _watch_notes(request: str) -> str | None:
            """Watching stopped (watch_mode.py): her notes on the show, never said aloud."""
            if ha_agent is None or not await DIRECT.wanted():
                return None
            return await ha_agent.direct.quiet_request(request, "show notes")

        WATCH.on_notes = _watch_notes

        async def _watch_diary(request: str) -> str | None:
            """Some while after watching stopped (watch_mode.py): her diary entry on it, never
            said aloud, in the conversation they watched in (None: it's closed, or no direct brain)."""
            if ha_agent is None or not await DIRECT.wanted():
                return None
            return await ha_agent.direct.quiet_request(request, "diary", only_open=True, covers_conversation=True)

        WATCH.on_diary = _watch_diary

        async def _eyes_ready() -> bool:
            """Whether she can have a look of her own (only her direct brain sees pictures)."""
            return ha_agent is not None and await DIRECT.wanted()

        async def _eyes_look(text: str, pictures: list[bytes]) -> str:
            """A look of her own between turns in active mode (eyes.py): a turn of her own with
            the pictures, only if she's free right now."""
            if not await _eyes_ready():
                return "direct brain off"
            return await _say_unprompted("", wait_s=0, agent_text=text, images=pictures, kind="eyes", only_her=True)

        async def _eyes_glance(text: str, picture: bytes) -> str | None:
            """Her quiet glance before a look of her own (eyes.py): where she'd like to look
            properly. None when she can't glance (then her look goes without)."""
            if not await _eyes_ready():
                return None
            return await eyes_glance(text, picture)

        EYES.connect(active=lambda: ACTIVE.on, free=lambda: ACTIVE.free, on_look=_eyes_look,
                     on_glance=_eyes_glance, ready=_eyes_ready)
        EYES.on_shift = WATCH.shift_room_view
        MIC_TEST.connect(self._send_phase,
                         lambda: bool(self._websockets) and phase_emitter._current in (None, "idle") and not ACTIVE.on)

        # With the main persona turned off, pages show her from the start instead of
        # his body for the half minute until the startup switch to her.
        AVATAR.send({"type": "persona", "value": PERSONA.second_name if PERSONA.only_second else PERSONA.main_name})
        main_instructions = openai_service._session_properties.instructions
        switch_lock = asyncio.Lock()

        def _persona_settings(target: str) -> tuple[str, list[str]]:
            if target == SECOND:
                return PERSONA.second_instructions + avatar_instructions(), ["text"]
            return main_instructions, ["audio"]

        # While a Home Assistant agent answers for the second persona the realtime
        # session only listens: OpenAI still decides when the user has finished
        # and transcribes it, but creates no replies of its own.
        default_create_response = getattr(
            openai_service._session_properties.audio.input.turn_detection, "create_response", None)

        def _turn_detection_change(target: str):
            """Set create_response for `target` in the session properties; the new turn detection if it changed."""
            audio_input = openai_service._session_properties.audio.input
            current = audio_input.turn_detection
            if current is None or not hasattr(current, "create_response") or default_create_response is None:
                return None
            want = False if (target == SECOND and AGENT_MODE.enabled) else default_create_response
            if current.create_response == want:
                return None
            audio_input.turn_detection = current.model_copy(update={"create_response": want})
            return audio_input.turn_detection

        async def _send_turn_detection(turn_detection) -> None:
            # The whole audio input (transcription, noise reduction too), so the
            # update can't drop the transcription the agent depends on.
            await openai_service.send_client_event(openai_rt_events.SessionUpdateEvent(
                session=openai_rt_events.SessionProperties(audio=openai_rt_events.AudioConfiguration(
                    input=openai_service._session_properties.audio.input))
            ))
            logger.info(f"🧠 realtime replies {'on' if turn_detection.create_response else 'off (the HA agent answers)'}")

        async def _sync_agent_mode() -> None:
            """At each wake: re-read the agent switch and update the session if that changes anything."""
            try:
                await AGENT_MODE.refresh()
                change = _turn_detection_change(PERSONA_STATE.active)
                if change is not None:
                    await _send_turn_detection(change)
            except Exception as e:
                logger.warning(f"🧠 couldn't update the agent mode: {e!r}")

        def _situation() -> str:
            return " ".join(filter(None, [describe_activity(), ACTIVE.situation()]))

        async def _answer_with_agent(text: str) -> None:
            TURN_LIVENESS.tool_started()   # keeps the thinking watchdog from giving up while the agent works
            # Her direct brain speaks while it writes (claude_brain.py): the first piece opens
            # the reply. Her agent's reply comes back whole and is spoken below, as before.
            streamed = agent_replies.stream()
            _agent_task["reply"] = streamed
            try:
                reply = await ha_agent.ask(text, avatar_instructions(for_agent=True), _situation(),
                                           aside=ACTIVE.take_aside(), on_text=streamed.say)
            except asyncio.CancelledError:
                logger.info("🧠 agent answer dropped (stopped or superseded)")
                await streamed.end()   # what she already said stays said; no more of it
                raise
            except Exception as e:
                logger.warning(f"🧠 agent failed: {e!r}")
                reply = "" if streamed.started else "Sorry, I couldn't get an answer just now."
            finally:
                TURN_LIVENESS.tool_finished()
            if _agent_task["text"] == text:
                _agent_task["text"] = ""
            ACTIVE.note_reply(reply)
            if streamed.started:
                await streamed.end()
                return
            if not reply.strip():   # nothing to speak, so nothing would end the turn
                await phase_emitter.force_idle("empty reply")
                return
            await agent_replies.speak(reply)

        async def _quick_switch_persona(target: str) -> bool:
            """Swap persona at a wake word, without a new session or a greeting.

            Runs while the user is about to speak, so it only sends a minimal
            session.update (instructions + output modality): the turn detection
            and audio buffer are left alone. Returns True if anything changed.
            """
            if target == PERSONA_STATE.active:
                return False
            instructions, modalities = _persona_settings(target)
            props = openai_service._session_properties
            props.instructions, props.output_modalities = instructions, modalities
            PERSONA_STATE.active = target
            name = PERSONA.second_name if target == SECOND else PERSONA.main_name
            await openai_service.send_client_event(openai_rt_events.SessionUpdateEvent(
                session=openai_rt_events.SessionProperties(instructions=instructions, output_modalities=modalities)
            ))
            if agent_replies is not None:
                await AGENT_MODE.refresh()
                change = _turn_detection_change(target)
                if change is not None:
                    await _send_turn_detection(change)
            logger.info(f"👥 wake word → {name}")
            AVATAR.send({"type": "persona", "value": name})
            return True

        self.quick_switch_persona = _quick_switch_persona

        async def _refresh_avatar_instructions() -> None:
            """The editor saved new moods/gestures, or she sat/stood/danced: tell the live second-persona session."""
            if PERSONA_STATE.active != SECOND:
                return
            instructions, _ = _persona_settings(SECOND)
            openai_service._session_properties.instructions = instructions
            try:
                await openai_service.send_client_event(openai_rt_events.SessionUpdateEvent(
                    session=openai_rt_events.SessionProperties(instructions=instructions)
                ))
                logger.info("🧍 avatar instructions updated in the live session")
            except Exception as e:
                logger.warning(f"🧍 could not update the live session's avatar instructions: {e!r}")

        AVATAR.on_layout_saved = _refresh_avatar_instructions
        AVATAR.on_activity = _refresh_avatar_instructions

        async def _on_touch(speak: bool) -> None:
            """The hand on the avatar page touched her (avatar.py, _touched): her notes
            say so; if the zone's count or time came up, she reacts out loud (only if
            she's free, a touch isn't worth waiting for); and a finished touch drops
            out of her notes again after TOUCH_NOTE_S."""
            touch = AVATAR.touch
            await _refresh_avatar_instructions()
            if speak and PERSONA_STATE.active == SECOND:
                result = await _say_unprompted(
                    f"Nobody spoke to you. This just happened to you: {touch['told']}. React to it out loud.",
                    wait_s=0,
                    agent_text=f"(Not said by the user. This just happened to you: {touch['told']}.)",
                )
                logger.info(f"🖐 she reacts out loud: {result}")
            if not touch["ongoing"]:
                await asyncio.sleep(TOUCH_NOTE_S + 1)
                if AVATAR.touch is touch:
                    AVATAR.touch = None
                    await _refresh_avatar_instructions()

        AVATAR.on_touch = _on_touch

        async def _switch_persona(option: str, greet: bool = True) -> None:
            """Make the persona named by the input_select option active."""
            target = PERSONA.persona_for_option(option)
            async with switch_lock:
                if target == PERSONA_STATE.active:
                    return
                # Let a conversation in progress (e.g. the "switch to ..." request
                # itself) finish before the session is replaced.
                for _ in range(60):
                    if phase_emitter._current in (None, "idle"):
                        break
                    await asyncio.sleep(1)
                props = openai_service._session_properties
                props.instructions, props.output_modalities = _persona_settings(target)
                if agent_replies is not None:
                    await AGENT_MODE.refresh()
                    _turn_detection_change(target)   # sent with the fresh session below
                PERSONA_STATE.active = target
                name = PERSONA.second_name if target == SECOND else PERSONA.main_name
                logger.info(f"👥 switching persona -> {name}")
                AVATAR.send({"type": "persona", "value": name})
                # A fresh session: the new persona doesn't inherit the other's
                # conversation, and session.created re-sends the settings above.
                await openai_service.reset_conversation()
                for _ in range(40):
                    if getattr(openai_service, "_api_session_ready", False):
                        break
                    await asyncio.sleep(0.25)
            if greet:
                await _announce(
                    f"You ({name}) have just been switched on as the voice assistant. "
                    "Greet Espen in one short sentence."
                )

        self.switch_persona = _switch_persona

        # The dangling-VAD guard can misfire: if OpenAI's VAD was still "in
        # speech" from before the wake, the user's real question closes that
        # segment, the stop looks dangling, and its reply gets cancelled. The
        # transcript then shows real words. Remember when the guard cancelled a
        # reply so the transcript handler below can answer it after all.
        _dangling = {"armed_at": 0.0, "cancelled_at": 0.0}

        def _arm_dangling_kill():
            _dangling["armed_at"] = time.monotonic()
            _interrupt_kill_until["t"] = time.monotonic() + INTERRUPT_KILL_WINDOW_S

        phase_emitter.set_kill_window_handlers(
            on_dangling=_arm_dangling_kill,
            on_real_speech=_clear_kill_window,
        )

        async def _on_user_transcript(text: str):
            # Saying the wake word straight into the request ("Okay Nabu, I think
            # I'm getting sick") can make the VAD close a turn on a scrap of the
            # wake word itself, transcribed as "s.". Its reply talks over the
            # real request, which then only gets answered afterwards as the next
            # turn (2026-10-17 13:36). Drop the scrap's reply.
            scrap = sum(c.isalpha() for c in text) <= 1 and time.monotonic() - _last_wake["t"] < 4.0
            if AGENT_MODE.active:
                if scrap or STALE_AUDIO.active or not text.strip():
                    return
                busy = (_agent_task["t"] is not None and not _agent_task["t"].done()
                        and not (_agent_task["reply"] is not None and _agent_task["reply"].started))
                # A "hmm" or "uh" while the agent is still working on an answer isn't a new
                # request: it used to replace it, and the answer (to "can you play it?",
                # whose song had already started) was never spoken (2026-10-19 13:27).
                if busy and _is_filler(text):
                    logger.info(f"🧠 filler while the agent is answering ({text!r}) → ignored")
                    return
                # More words while it's still answering: the VAD cut the user off at a pause.
                # Ask about all of it, not just the end, which on its own made no sense
                # ("Should we find out which song this is?" without the song, 13:26).
                if busy:
                    _agent_task["t"].cancel()
                    text = f"{_agent_task['text']} {text}".strip()
                _agent_task["text"] = text
                _agent_task["t"] = asyncio.create_task(_answer_with_agent(text))
                return
            if scrap:
                try:
                    await openai_service.send_client_event(openai_rt_events.ResponseCancelEvent())
                    logger.info(f"🧹 scrap right after the wake word ({text!r}) → response.cancel")
                except Exception as e:
                    logger.info(f"🧹 wake-word scrap cancel no-op ({e!r})")
                return
            if time.monotonic() - _dangling["cancelled_at"] > 5.0:
                return
            if STALE_AUDIO.active or len(text.split()) < 2:
                return
            _dangling["cancelled_at"] = 0.0
            _clear_kill_window()
            try:
                await openai_service.send_client_event(openai_rt_events.ResponseCreateEvent())
                logger.info("🔁 turn dropped as dangling VAD had real words → answering it after all")
            except Exception as e:
                logger.warning(f"⚠️ could not re-create response for dropped turn: {e!r}")

        async def _on_realtime_transcript(text: str):
            # The realtime session's own transcript (wake-word turns; active mode transcribes
            # itself). Now and then it comes back in another language (transcribe.py): then
            # whisper-1 gets the mic audio since the wake or the last transcript.
            heard_from = max(_last_wake["t"], _last_transcript["t"])
            _last_transcript["t"] = time.monotonic()
            if AGENT_MODE.active and text.strip() and not STALE_AUDIO.active:
                text = await make_english(text, RECENT_MIC.since(heard_from), RECENT_MIC.rate)
            await _on_user_transcript(text)

        self._user_transcript_handler = _on_realtime_transcript

        # Active mode (active_mode.py): he talks without waking the device.
        async def _take_active_turn(text: str) -> bool:
            if not AGENT_MODE.active:
                await ACTIVE.stop("her agent is off")
                return False
            if phase_emitter._current == "replying":
                return False
            if tts_service is not None:
                asyncio.create_task(tts_service.ensure_connected())
            phase_emitter.note_device_mic_opened()
            await phase_emitter.note_turn()
            await _on_user_transcript(text)
            return True

        async def _woken_while_active() -> None:
            phase_emitter.note_device_mic_opened()
            _last_wake["t"] = time.monotonic()
            PC_LINK.note_he_spoke(_last_wake["t"])
            if tts_service is not None:
                asyncio.create_task(tts_service.ensure_connected())
            if await phase_emitter.barge_in():
                if agent_replies is not None:
                    agent_replies.cancel_speaking()   # a reply still being written stops there
                await phase_emitter._emit("idle")   # active mode listens from here

        async def _tell_device(value: str) -> None:
            await self.broadcast_json({"type": "phase", "value": value})

        # He went on talking while she worked out her answer: drop it (active_mode.py
        # then gives her all of it). What she'd been asked, or "" if it's too late.
        async def _take_back_active_turn() -> str:
            task = _agent_task["t"]
            speaking = _agent_task["reply"] is not None and _agent_task["reply"].started
            if task is None or task.done() or speaking or phase_emitter._current == "replying":
                return ""
            said, _agent_task["text"] = _agent_task["text"], ""
            task.cancel()
            await phase_emitter.force_idle("he went on talking")
            return said

        # Somebody began talking just as she was about to answer (active mode): her answer
        # waits before its first word, unless she has begun it. True if it's held.
        def _hold_active_reply() -> bool:
            task, reply = _agent_task["t"], _agent_task["reply"]
            if (agent_replies is None or task is None or task.done() or (reply is not None and reply.started)
                    or phase_emitter._current == "replying"):
                return False
            agent_replies.hold()
            return True

        def _release_active_reply() -> None:
            if agent_replies is not None:
                agent_replies.release()

        # He talked over her (active mode): she stops, like when he wakes her mid-reply.
        # What's left of her reply isn't sent; the device plays out its short buffer.
        async def _interrupted_by_him() -> None:
            AVATAR.send({"type": "interrupt"})
            if await phase_emitter.barge_in():
                if agent_replies is not None:
                    agent_replies.cancel_speaking()   # a reply still being written stops there
                await phase_emitter._emit("idle")   # active mode listens from here

        def _log_overheard(text: str) -> None:
            memory.log_turn(ha_agent.conversation if ha_agent else None, "overheard", text, "", "")

        ACTIVE.connect(
            phase=lambda: phase_emitter._current,
            send_listening=lambda: _tell_device("listening"),
            send_idle=lambda: _tell_device("idle"),
            send_replying=lambda: _tell_device("replying"),
            take_turn=_take_active_turn,
            take_back=_take_back_active_turn,
            interrupt=_interrupted_by_him,
            woken=_woken_while_active,
            page=AVATAR.send,
            overheard=_log_overheard,
            hold_reply=_hold_active_reply,
            release_reply=_release_active_reply,
            he_talks=EYES.he_talks,
        )

        if self._serializer is not None:
            self._serializer.set_interrupt_handler(_on_device_interrupt)
            self._serializer.set_session_start_handler(_on_device_session_start)
            self._serializer.set_mic_flush_handler(_on_device_mic_flush)
            self._serializer.set_wake_handler(_on_device_wake)
            self._serializer.set_output_gate(lambda: phase_emitter.barged)

        return pipeline, runner, task
    
    def extract_client_id(self, websocket) -> str:
        """
        Extract client ID from websocket connection.
        
        Args:
            websocket: WebSocket connection object
            
        Returns:
            Client ID string
        """
        client_ip = None
        if hasattr(websocket, 'client') and websocket.client:
            client_ip = websocket.client.host
        elif hasattr(websocket, 'remote_address'):
            client_ip = str(websocket.remote_address[0]) if websocket.remote_address else None
        
        if not client_ip:
            client_ip = f"unknown_{uuid.uuid4().hex[:8]}"
            logger.warning("⚠️ Could not extract client IP, using generated ID")

        return client_ip

    async def _send_json(self, websocket, obj: dict) -> None:
        """Send a JSON object to one device as a TEXT websocket frame.

        IMPORTANT: use COMPACT separators (no space after ':' or ','). The Voice
        PE va_client does a literal substring match on `"value":"<phase>"`
        (va_client.cpp handle_text_), so the default json.dumps output
        `"value": "listening"` (with a space) would NOT match and the device
        would silently ignore every phase. Compact output `"value":"listening"`
        matches. This is what made listening/thinking/replying never reach the
        device (LED stuck idle, no-speech watchdog never cancelled).
        """
        try:
            await websocket.send(json.dumps(obj, separators=(",", ":")))
        except Exception as e:
            logger.warning(f"⚠️ Could not send {obj.get('type')} to device: {e!r}")

    async def broadcast_json(self, obj: dict) -> None:
        """Send a JSON object to every connected device as a TEXT frame."""
        for ws in list(self._websockets):
            await self._send_json(ws, obj)

    def _dispatch_user_transcript(self, text: str) -> None:
        """Hand a user transcript to the pipeline's handler (set in build_pipeline)."""
        handler = getattr(self, "_user_transcript_handler", None)
        if handler is not None:
            asyncio.create_task(handler(text))

    async def broadcast_request_follow_up(self) -> None:
        """Ask every connected device to open the mic for one answer."""
        if ACTIVE.on:   # it's open anyway
            return
        await self.broadcast_json({"type": "request_follow_up"})

    async def broadcast_phase(self, value: str) -> None:
        """Send a va_client phase message to every connected device."""
        if MIC_TEST.recording:   # the mic test holds the device's phase itself
            return
        await self._send_phase(value, ACTIVE.device_phase(value))   # in active mode its mic stays open

    async def _send_phase(self, value: str, to_device: str | None = None) -> None:
        # TEMP instrumentation: log the broadcast + how many device sockets we
        # think are connected (was debug).
        logger.info(f"➡️ broadcast phase '{value}' to {len(self._websockets)} device(s)")
        await self.broadcast_json({"type": "phase", "value": to_device or value})
        AVATAR.send({"type": "phase", "value": value})
    
    def setup_event_handlers(
        self,
        transport: WebsocketServerTransport,
        on_client_connected_callback: Callable[[str], Awaitable[None]],
        on_client_disconnected_callback: Optional[Callable[[str], None]] = None,
        openai_service_getter: Optional[Callable[[str], Optional[OpenAIRealtimeLLMService]]] = None
    ):
        """
        Setup WebSocket event handlers.
        
        Args:
            transport: The WebSocket transport instance
            on_client_connected_callback: Async callback function(client_id) called when client connects
            on_client_disconnected_callback: Optional callback function(client_id) called when client disconnects
            openai_service_getter: Optional function(client_id) -> OpenAIRealtimeLLMService to get service for interrupt
        """
        @transport.event_handler("on_client_connected")
        async def on_client_connected(transport: WebsocketServerTransport, websocket):
            """Handle new WebSocket client connection."""
            client_id = self.extract_client_id(websocket)
            logger.info(f"🔗 New WebSocket connection from IP: {client_id}")
            # Track the raw connection so we can push phase/control TEXT frames.
            self._websockets.add(websocket)
            # Handshake ack expected by the va_client protocol (server -> device
            # "hello"). The Voice PE firmware tolerates its absence, but sending
            # it keeps both sides in lockstep with the documented protocol.
            # follow_up_ms tells the device how long to keep the mic open after a
            # reply (post-reply follow-up window); 0/absent = turn-based. Sent on
            # every connect so an add-on config change takes effect on reconnect.
            await self._send_json(
                websocket,
                {
                    "type": "hello",
                    "audio_out": "pcm",
                    "follow_up_ms": self.follow_up_ms,
                    "follow_up_open_delay_ms": self.follow_up_open_delay_ms,
                    "wake_open_delay_ms": self.wake_open_delay_ms,
                    "playback_prebuffer_ms": self.playback_prebuffer_ms,
                },
            )
            await on_client_connected_callback(client_id)

        @transport.event_handler("on_client_disconnected")
        async def on_client_disconnected(transport: WebsocketServerTransport, websocket, *args, **kwargs):
            """Handle client disconnection."""
            self._websockets.discard(websocket)
            client_id = self.extract_client_id(websocket)
            if client_id:
                logger.info(f"🔌 Client {client_id} disconnected")
                if on_client_disconnected_callback:
                    on_client_disconnected_callback(client_id)
        
        # Handle text messages from client (e.g., interrupt messages)
        @transport.event_handler("on_client_message")
        async def on_client_message(transport: WebsocketServerTransport, websocket, message):
            """Handle text messages from WebSocket client."""
            try:
                client_id = self.extract_client_id(websocket)
                
                # Try to parse as JSON
                if isinstance(message, bytes):
                    message = message.decode('utf-8')
                
                try:
                    data = json.loads(message)
                    message_type = data.get("type")
                    
                    if message_type == "interrupt":
                        logger.info(f"🛑 Interrupt received from client {client_id}")
                        
                        # Get OpenAI service for this client
                        openai_service = None
                        if openai_service_getter:
                            openai_service = openai_service_getter(client_id)
                        
                        if openai_service:
                            # Send interrupt event to OpenAI Realtime API
                            # The interrupt event tells OpenAI to stop speaking and listen for user input
                            try:
                                # Try to send interrupt event directly to the service
                                # OpenAI Realtime API expects: {"type": "response.interrupt"}
                                if hasattr(openai_service, 'send_interrupt'):
                                    await openai_service.send_interrupt()
                                    logger.info(f"✅ Interrupt sent to OpenAI service for client {client_id}")
                                elif hasattr(openai_service, 'push_event'):
                                    # Send interrupt event via push_event
                                    await openai_service.push_event({"type": "response.interrupt"})
                                    logger.info(f"✅ Interrupt event sent to OpenAI service for client {client_id}")
                                elif hasattr(openai_service, '_send_event'):
                                    # Try private method if available
                                    await openai_service._send_event({"type": "response.interrupt"})
                                    logger.info(f"✅ Interrupt sent via _send_event to OpenAI service for client {client_id}")
                                else:
                                    # Fallback: log warning
                                    logger.warning(f"⚠️ Could not find method to send interrupt to OpenAI service. Available methods: {[m for m in dir(openai_service) if not m.startswith('__')]}")
                            except Exception as e:
                                logger.error(f"❌ Error sending interrupt to OpenAI service: {e}", exc_info=True)
                        else:
                            logger.warning(f"⚠️ No OpenAI service found for client {client_id}, cannot send interrupt")
                    elif message_type == "start":
                        # va_client sends {"type":"start"} on connect. The
                        # pipeline already streams continuously with server VAD,
                        # so there's nothing to start here — just acknowledge.
                        logger.debug(f"▶️ start from client {client_id}")
                    elif message_type == "ping":
                        # Keepalive. Reply with pong on the same connection.
                        await self._send_json(websocket, {"type": "pong"})
                    else:
                        logger.debug(f"📨 Received message from client {client_id}: {message_type}")
                        
                except json.JSONDecodeError:
                    logger.debug(f"📨 Received non-JSON message from client {client_id}: {message[:100]}")
                    
            except Exception as e:
                logger.error(f"❌ Error handling client message: {e}", exc_info=True)
    
    async def cleanup(self):
        """Cleanup WebSocket handler resources."""
        if self.runner:
            try:
                await self.runner.cancel()
            except Exception as e:
                logger.warning(f"⚠️ Error cancelling runner: {e}")
        
        if self.transport:
            try:
                if hasattr(self.transport, 'stop'):
                    await self.transport.stop()
            except Exception as e:
                logger.warning(f"⚠️ Error stopping transport: {e}")

