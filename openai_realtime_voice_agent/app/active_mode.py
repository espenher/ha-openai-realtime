"""Active mode: she keeps listening without a wake word, and may stay silent.

Turned on by her own [stay active] tag (when Espen asks her to stay) and off by
[stop listening], the button on the Voice PE pressed twice while she's listening (or the
"stop" word said twice: once could be anything a game shouts), or when he hasn't said
anything for ACTIVE_MODE_MINUTES.

While it's on:
- The device is told "listening" whenever nothing else is going on, which keeps its mic
  open. With ACTIVE_MODE_INTERRUPT (the default) it's told "listening" while she talks
  too: it plays her voice whatever it's told, and only closes its mic for "replying".
  Then he can talk over her: once his voice has been made out over hers for INTERRUPT_S
  (or at once, when it's plainly his), she stops (interrupt), and gets what he says next,
  with a note that she was cut off.
  Each answer leaves a log line with numbers on how she sounded in the mic.
- The mic doesn't go to OpenAI's realtime session. his_speech.py, on this machine, finds
  what Espen says by his voice print, and leaves everybody and everything else out. Only
  that is transcribed (transcribe.py), and a tiny sound that comes back as a whole sentence
  is dropped (made_up). When it ends while she talks, the mic is closed and its audio
  dropped until she's done, so none of it reaches the realtime session either.
- He's done when he's quiet for a moment (his_speech.py), and then a little longer
  (_goes_on): longer still when his words sound unfinished ("... and", a trailing comma),
  so a pause to think doesn't hand her half a thought. If he goes on while she's still
  working out her answer, that answer is dropped and she gets all of it (take_back).
  Making out his voice takes a second of speech, and her answer can be ready sooner. So
  when anybody starts talking before she has begun, her answer waits (hold_reply) until
  it's clear whose voice it is: his, and it's dropped as above; anybody else's (or a
  sound), and she says it at once (_wait_for_him).
- What he says is for her if he began saying it within ACTIVE_MODE_WINDOW_SECONDS of
  their last exchange, if it has her name in it, if it's a question, or if it's more than
  a few words within FOLLOW_UP_S of her last answer. She gets it like any other turn, with
  a hidden note on how likely it is to be for her (WHY), and may answer just [quiet] if it
  isn't. The avatar page says when she heard him and stays silent.
- The rest she isn't asked about. It goes in the chat log as overheard, and she gets the
  last few lines of it along with the next turn (hidden, "not necessarily to you"); it
  doesn't count as having talked.

Only with a Home Assistant agent answering for her (ha_agent.py). Needs his voice print,
in VOICEPRINT (PUT /voiceprint on the avatar port; LolaMicTest/make_voiceprint.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from pathlib import Path

import numpy as np

from app.his_speech import HisSpeech, Unknown, Utterance
from app.pc_link import PC_LINK
from app.transcribe import transcribe
from app.voice_models import RATE, SpeechDetector, TurnEnd, VoicePrint

logger = logging.getLogger(__name__)

VOICEPRINT = Path(os.environ.get("VOICEPRINT", "/data/voiceprint.json"))
LENIENT_S = 10          # a short answer is let through more easily this long after she's talked
HOLD_EVERY_S = 10       # the device is reminded to keep listening, in case it reconnected
OVERHEARD_LINES = 8
OVERHEARD_S = 600       # older lines aren't passed on
TWICE_S = 6             # two stops within this end it
WOKEN_S = 15            # what he says this long after the wake word is what he woke her for
CLOSE = 0.15            # speech that isn't his but sounds this much like him is worth a log line
BUSY_PIECES = 250       # this much mic audio waiting (4 s) means the models can't keep up
FOLLOW_UP_S = 180       # after her last answer, more than a few words may still be for her ...
FOLLOW_UP_WORDS = 6     # ... from this many words on
# When he's done: after an utterance ends, he gets this long to go on before she's asked ...
GRACE_S = 0.8
UNFINISHED_S = 2.0      # ... this long when it sounds unfinished, or was cut off ("other voice", "too long")
MAKE_OUT_S = 1.2        # speech that began again gets this much longer to be made out as his
WAIT_FOR_HIM_S = 1.5    # her ready answer waits at most this long while it's made out whether it's him
# Talking over her: his voice made out this long over hers stops her ...
INTERRUPT_S = 0.6
OVER_HER_LIMIT = 0.35   # ... once it has sounded this much like him (a little stricter than usual)
PLAINLY_HIS = 0.45      # ... and at once, from this (her own voice in the mic scored under 0.2)
CLOSING_MAX_S = 120     # when she ends it mid-answer, the mic is kept from anyone until she's done, at most this long
# A sound shorter than NOISE_S that barely sounds like him (voice under NOISE_VOICE) but comes
# back as NOISE_WORDS or more words was made up: with almost nothing to go on, the transcriber
# writes a likely sentence from the words it's hinted with ("Turn the lights to sunset."). His
# real short answers came back as 1-3 words; the four made-up ones (Nov 29 to Dec 5) as 4-6.
NOISE_S = 0.8
NOISE_VOICE = 0.35
NOISE_WORDS = 4
# Words a sentence doesn't end on, even with a full stop after them ("on", "for" and
# "that" do: "Turn the lights on.").
UNFINISHED_WORDS = set("and but or because cause cuz um uh uhm erm the a an my your our their if than".split())

# Why what he said is taken to be for her, as she's told it along with his words.
WHY = {
    "woken": "He woke you to say this: it's for you.",
    "name": "He said your name: answer him.",
    "talking": "You two were just talking: take it as said to you, unless it clearly isn't.",
    "follow-up": ("You talked a few minutes ago, so this may carry on from that: answer if it does. If it's "
                  "clearly said to someone else, or about a game or a video, [quiet]."),
    "question": "You two haven't talked for a bit, but it's a question: it may be for you.",
}


def sounds_unfinished(text: str) -> bool:
    """Does it stop mid-thought? (A trailing comma or dash, "...", no full stop, or a last
    word like "and".)"""
    text = text.strip()
    if not text:
        return False
    if text.endswith((",", "-", "–", "—", "...", "…")) or text[-1] not in ".?!\"'”’)":
        return True
    words = re.findall(r"[a-z']+", text.lower())
    return bool(words) and words[-1] in UNFINISHED_WORDS


def made_up(seconds: float, voice: float, text: str) -> bool:
    """Did the transcriber make a sentence out of a tiny sound? (See NOISE_S.)"""
    return seconds < NOISE_S and voice < NOISE_VOICE and len(text.split()) >= NOISE_WORDS

TAG = re.compile(r"\[[^\]\n]{0,300}\]\s*")


def is_quiet(reply: str) -> bool:
    """Did she choose to say nothing? (Only tags, with [quiet] among them.)"""
    return "[quiet]" in reply.lower() and not TAG.sub("", reply).strip()


def _db(audio: np.ndarray) -> float:
    """How loud, in dB below full scale."""
    return 20 * float(np.log10(np.sqrt(np.mean(np.square(audio))) + 1e-9)) if len(audio) else -180.0


def _seconds(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.environ.get(name, "") or default))
    except ValueError:
        return default


class ActiveMode:
    def __init__(self) -> None:
        self.on = False
        self._ever_on = False
        self._his: HisSpeech | None = None
        self._voice: VoicePrint | None = None
        self._tasks: list[asyncio.Task] = []
        self._audio: asyncio.Queue = asyncio.Queue()        # mic audio; None: forget what was heard
        self._utterances: asyncio.Queue = asyncio.Queue()
        self._deaf = False            # while she talks
        self._mic_at = 0.0            # when mic audio last came
        self._said: list[str] = []    # transcribed, while he goes on talking
        self._said_from = 0.0         # when he began saying it
        self._handed_over = False     # she's working out an answer to what he said (not talking yet)
        self._replied_at = 0.0        # when her last answer (not [quiet]) ended
        self._her_talking = False     # she's talking, and the mic is open (talking over her)
        self._over_her_since = None   # when his voice was made out over hers
        self._cut_off = False         # her last answer was cut off by him (she's told, once)
        self._her = {}                # numbers on how she sounds in the mic, this answer
        self._room_db = None          # the mic's usual level when nobody talks
        self._why = ""                # why his last words are for her (a key of WHY)
        self._overheard: deque = deque(maxlen=OVERHEARD_LINES)   # (when, text)
        self._window_until = 0.0      # until when what he says is taken to be for her
        self._window_before = 0.0     # what that was before the last turn
        self._quiet = False           # her last answer was [quiet]
        self._lenient_until = 0.0
        self._heard_at = 0.0          # when he last said something
        self._woken_at = 0.0
        self._stopped_at = 0.0        # the last stop while listening
        self._looking = False         # the page shows her listening to him
        self._closing_at = 0.0        # when it ended while she talked: mic audio is dropped until she's done
        self._send_replying = None
        self._hold_reply = self._release_reply = None
        self._he_talks = None
        self._holding = False         # her answer waits: somebody began talking (_wait_for_him)

    # ---------- setup ----------

    async def load(self) -> None:
        """Load the models (at startup). Without them, active mode just isn't offered."""
        try:
            await asyncio.to_thread(self._load)
        except Exception as e:
            logger.warning(f"🎧 active mode isn't available: {e!r}")

    def _load(self) -> None:
        voice, turn_end = VoicePrint(), TurnEnd()
        noise = np.random.default_rng(0).normal(0, 0.01, int(1.5 * RATE)).astype(np.float32)
        took = []
        for model in (voice.of, turn_end):
            model(noise)   # the first time is slower
            start = time.perf_counter()
            model(noise)
            took.append((time.perf_counter() - start) * 1000)
        voice.load(VOICEPRINT)
        self._voice, self._his = voice, HisSpeech(SpeechDetector(), voice, turn_end)
        logger.info(f"🎧 active mode's models loaded (voice check {took[0]:.0f} ms, end of turn {took[1]:.0f} ms); "
                    + (f"{len(voice.known)} voice prints" if voice.known is not None else "no voice print yet"))

    def connect(self, *, phase, send_listening, send_idle, take_turn, take_back, interrupt, woken, page,
                overheard, send_replying=None, hold_reply=None, release_reply=None, he_talks=None) -> None:
        """phase(): her current phase. send_listening(), send_idle(), send_replying(): async, to the device.
        take_turn(text): async, she gets what he said; False if she can't now.
        take_back(): async, drops the answer she's working out; what she'd been asked ("" if
        it was too late). interrupt(): async, she stops talking (he talked over her).
        woken(): async, the wake word was said. page(message): to the avatar pages.
        overheard(text): what he said that she isn't asked about (chat log).
        hold_reply(): her answer waits before its first word; False if she has begun it (or
        there's none). release_reply(): it may go on. he_talks(): he began talking (her eyes
        turn back to him, eyes.py)."""
        self._phase, self._send_listening, self._send_idle = phase, send_listening, send_idle
        self._send_replying = send_replying
        self._hold_reply, self._release_reply = hold_reply, release_reply
        self._he_talks = he_talks
        self._take_turn, self._take_back, self._interrupt, self._on_woken = take_turn, take_back, interrupt, woken
        self._page, self._log_overheard = page, overheard
        self._talk_over = os.environ.get("ACTIVE_MODE_INTERRUPT", "true").strip().lower() != "false"
        self._window_s = _seconds("ACTIVE_MODE_WINDOW_SECONDS", 45)
        self._minutes = _seconds("ACTIVE_MODE_MINUTES", 30)

    @property
    def available(self) -> bool:
        return self._his is not None and self._voice.known is not None

    @property
    def free(self) -> bool:
        """On, and nothing going on: nobody talking, nothing of his waiting or being answered,
        she isn't talking (her eyes may give her a look of her own then, eyes.py)."""
        return (self.on and self._his is not None and not self._his.speaking and not self._his.talking
                and not self._said and self._utterances.empty() and not self._handed_over
                and not self._her_talking and not self._deaf)

    def save_voiceprint(self, sent: dict) -> int:
        """Store his voice prints; how many there are."""
        prints = np.array(sent["prints"], np.float32)
        if prints.ndim != 2 or not 1 <= len(prints) <= 50:
            raise ValueError("prints must be a list of rows of numbers")
        VOICEPRINT.parent.mkdir(parents=True, exist_ok=True)
        VOICEPRINT.write_text(json.dumps({"prints": prints.tolist()}), encoding="utf-8")
        if self._voice is not None:
            self._voice.load(VOICEPRINT)
        return len(prints)

    # ---------- on and off ----------

    async def start(self) -> None:
        if self.on:
            return
        if not self.available:
            logger.warning("🎧 active mode can't start: no models or no voice print")
            return
        now = time.monotonic()
        self.on = self._ever_on = True
        self._closing_at = 0.0
        self._audio, self._utterances = asyncio.Queue(), asyncio.Queue()
        self._audio.put_nowait(None)
        self._deaf = self._phase() == "replying"
        self._said, self._why, self._quiet, self._looking = [], "", False, False
        self._handed_over = self._her_talking = self._cut_off = False
        self._her = {}
        self._overheard.clear()
        self._heard_at, self._window_until, self._mic_at = now, now + self._window_s, now
        self._tasks = [asyncio.create_task(self._keep_on(job)) for job in (self._listen, self._answer, self._watch)]
        self._page({"type": "active", "value": True})
        logger.info("🎧 active mode on")
        if self._phase() in (None, "idle"):
            await self._send_listening()

    async def _keep_on(self, job) -> None:
        """Run one of its jobs, again if it fails."""
        while self.on:
            try:
                await job()
                return
            except Exception as e:
                logger.warning(f"🎧 {job.__name__} failed, starting it again: {e!r}")
                await asyncio.sleep(1)

    async def stop(self, why: str) -> None:
        if not self.on:
            return
        held_open = self._her_talking   # the device was told "listening" while she talks
        self.on, self._why, self._her_talking = False, "", False
        if self._his is not None:
            self._his.scores = None
        me = asyncio.current_task()
        for task in self._tasks:
            if task is not me:
                task.cancel()
        self._page({"type": "active", "value": False})
        logger.info(f"🎧 active mode off ({why})")
        if held_open and self._phase() == "replying":
            # Ended mid-answer ([stop listening] comes while she says goodnight): close the
            # mic, as on any answer. Until she's done, whatever it still hears (her own voice,
            # a sound) would go to the wake-word session, which took that for him, cut her
            # off, and had its transcriber make a question of it.
            self._closing_at = time.monotonic()
            logger.info("🎧 her mic is closed until she's done")
            if self._send_replying is not None:
                await self._send_replying()
        elif self._phase() in (None, "idle"):
            await self._send_idle()

    def tag_action(self, value: str):
        """What one of her tags asks for here (an async function), if anything."""
        if value == "stay active":
            return self.start
        if value == "stop listening":
            return lambda: self.stop("she ended it")
        if value == "quiet":
            return lambda: asyncio.sleep(0)   # ha_agent.py and note_reply deal with it
        return None

    # ---------- the device ----------

    def device_phase(self, value: str) -> str:
        """Her phase changed; what the device is told."""
        if not self.on:
            if value in ("idle", "listening"):   # she's done (or was woken): the mic is for the wake word again
                self._closing_at = 0.0
            return value
        if value == "replying":
            self._handed_over = False
            if self._talk_over:   # the mic stays open (and he isn't forgotten): he may talk over her
                if not self._her_talking:
                    self._her_talking, self._over_her_since, self._cut_off = True, None, False
                    self._her = {"from": time.monotonic(), "db": [], "stopped": None, "his_from": None}
                    self._his.scores = []
                return "listening"
            self._deaf = True
            self._audio.put_nowait(None)
        elif value == "idle":   # her turn is over: back to listening
            now = self._mic_at = time.monotonic()
            if self._deaf:   # (not when an answer was dropped: he may be talking right now)
                self._audio.put_nowait(None)
            self._deaf, self._handed_over = False, False
            if self._her_talking:
                self._her_talking = False
                self._log_her()
            if self._quiet:
                self._window_until = min(self._window_until, self._window_before)
            else:
                self._window_until, self._lenient_until = now + self._window_s, now + LENIENT_S
                self._replied_at = now
            self._quiet = self._looking = False
            return "listening"
        return value

    def on_audio(self, pcm: bytes) -> bool:
        """Mic audio. True if active mode took it."""
        if not self.on:
            if self._closing_at and time.monotonic() - self._closing_at < CLOSING_MAX_S:
                return True   # it ended mid-answer (stop): dropped, it isn't for anyone
            self._closing_at = 0.0
            return False
        self._mic_at = time.monotonic()
        if not self._deaf:
            self._audio.put_nowait(pcm)
        return True

    def on_wake(self) -> bool:
        """The wake word was said while active. True if that's dealt with."""
        if not self.on:
            self._closing_at = 0.0   # (woken while she finishes: what he says next is for the wake-word session)
            return False
        self._woken_at = time.monotonic()
        self._heard_at = self._woken_at
        self._window_until = self._woken_at + self._window_s
        self._audio.put_nowait(None)
        self._page({"type": "wake"})
        asyncio.create_task(self._after_wake())
        return True

    async def _after_wake(self) -> None:
        await self._on_woken()
        # Its no-speech timer runs from the wake; "listening" ends it. Said twice, since the
        # first one can arrive before the timer has started.
        for pause in (0.0, 0.7):
            await asyncio.sleep(pause)
            if self.on and self._phase() in (None, "idle", "listening"):
                await self._send_listening()

    def on_interrupt(self) -> bool:
        """"Stop", or the button. While she talks that's about her reply (False: the usual);
        while she listens, the second time ends active mode."""
        if not self.on or self._phase() not in (None, "idle"):
            return False
        twice = time.monotonic() - self._stopped_at < TWICE_S
        self._stopped_at = time.monotonic()
        asyncio.create_task(self._after_stop(twice))
        return True

    async def _after_stop(self, twice: bool) -> None:
        await asyncio.sleep(0.5)   # the device sends an interrupt before some wakes, too
        if not self.on or self._woken_at > self._stopped_at:
            return
        if twice:
            await self.stop("stopped at the Voice PE")
        else:   # the device has closed its mic
            logger.info("🎧 stop while listening: once more ends active mode")
            await self._send_listening()

    async def _watch(self) -> None:
        stuck = silent = False
        while True:
            await asyncio.sleep(HOLD_EVERY_S)
            if time.monotonic() - self._heard_at > self._minutes * 60:
                await self.stop(f"he hasn't said anything for {self._minutes:.0f} minutes")
                return
            if self._phase() in (None, "idle"):
                if self._deaf and stuck:   # a reply that never came
                    self._deaf = False
                stuck = self._deaf
                if not stuck:
                    await self._send_listening()
                    if silent != (time.monotonic() - self._mic_at > HOLD_EVERY_S):
                        silent = not silent
                        logger.warning("🎧 no mic audio is coming from the device" if silent
                                       else "🎧 mic audio is coming again")

    # ---------- what he says ----------

    async def _listen(self) -> None:
        late = False
        while True:
            pieces = [await self._audio.get()]
            while not self._audio.empty() and len(pieces) < 8:
                pieces.append(self._audio.get_nowait())
            if None in pieces:
                pieces = pieces[len(pieces) - pieces[::-1].index(None):]   # what came after the last one
                self._his.reset()
            if not pieces:
                continue
            if late != (self._audio.qsize() > BUSY_PIECES):
                late = not late
                if late:
                    logger.warning("🎧 the models can't keep up with the mic")
            self._his.lenient = time.monotonic() < self._lenient_until
            audio = np.frombuffer(b"".join(pieces), "<i2").astype(np.float32) / 32768
            level = _db(audio)
            if self._her_talking:
                self._her["db"].append(level)
            elif not self._his.talking:   # the room's own level, roughly
                self._room_db = level if self._room_db is None else 0.98 * self._room_db + 0.02 * level
            try:
                found = await asyncio.to_thread(self._his.feed, audio)
            except Exception as e:
                logger.warning(f"🎧 listening failed: {e!r}")
                self._his.reset()
                continue
            for event in found:
                if isinstance(event, Utterance):
                    event.started = time.monotonic() - (self._his.heard - event.at) / RATE
                    logger.info(f"🎧 Espen, {event.seconds:.1f}s (voice {event.score:.2f}, {event.ended})")
                    self._utterances.put_nowait(event)
                elif isinstance(event, Unknown):
                    if event.score >= CLOSE:
                        logger.info(f"🎧 not Espen's voice, {event.seconds:.1f}s (voice {event.score:.2f})")
                elif event == "speech":   # somebody began talking (it may be him)
                    if (self._handed_over and not self._holding and self._hold_reply is not None
                            and self._hold_reply()):
                        self._holding = True
                        asyncio.create_task(self._wait_for_him())
                else:   # he began talking
                    if self._he_talks is not None:
                        try:
                            self._he_talks()
                        except Exception as e:
                            logger.warning(f"🎧 her eyes couldn't turn back to him: {e!r}")
                    if self._handed_over and self._his.talking and not self._holding:   # (not just an "mm")
                        asyncio.create_task(self._went_on())
                    if time.monotonic() < self._window_until and self._phase() in (None, "idle"):
                        self._look(True)
            if self._her_talking:
                self._over_her()

    def _over_her(self) -> None:
        """While she talks: once his voice has been made out over hers for INTERRUPT_S (or
        at once, when it's plainly his), she stops."""
        if not self._his.talking:
            self._over_her_since = None
            return
        now = time.monotonic()
        if self._over_her_since is None:
            self._over_her_since = now
            if self._her.get("his_from") is None:   # (the check that made him out was his)
                self._her["his_from"] = max(0, len(self._his.scores or []) - 1)
        held = now - self._over_her_since
        best = self._his.best
        if (best >= PLAINLY_HIS or held >= INTERRUPT_S and best >= OVER_HER_LIMIT) and not self._her.get("stopped"):
            self._her["stopped"] = (now - self._her["from"], self._his.best, held)
            self._cut_off = True
            logger.info(f"🎧 he talked over her → she stops (his voice {self._his.best:.2f}, {held:.1f}s)")
            asyncio.create_task(self._interrupt())

    def _log_her(self) -> None:
        """Numbers on how she sounded in the mic while she talked (and whether he stopped her)."""
        her, scores = self._her, list(self._his.scores or [])
        self._his.scores, self._her = None, {}
        if not her:
            return
        mine = scores[:her["his_from"]] if her.get("his_from") is not None else scores   # before he talked
        db = sorted(her["db"])
        parts = [f"mic {np.median(db):.0f} dBFS, loudest {db[-1]:.0f}" if db else "no mic audio"]
        if self._room_db is not None:
            parts[0] += f" (room {self._room_db:.0f})"
        parts.append(f"her voice checked {len(mine)}×, highest {max(mine):.2f}, 90% under {np.percentile(mine, 90):.2f}"
                     if mine else "her voice not checked")
        if her.get("stopped"):
            at, score, held = her["stopped"]
            parts.append(f"he stopped her {at:.1f}s in (his voice {score:.2f} after {held:.1f}s)")
        elif her.get("his_from") is not None:
            parts.append(f"he talked, she wasn't stopped (best {max(scores[her['his_from']:] or [0]):.2f})")
        logger.info(f"🎧 while she talked ({time.monotonic() - her['from']:.1f}s): " + "; ".join(parts))

    async def _went_on(self) -> None:
        """He goes on talking while she works out her answer: drop it, and give her all of it."""
        self._handed_over = False
        said = await self._take_back()
        if said:
            logger.info("🎧 he went on talking → her answer is dropped, she gets all of it")
            self._said.insert(0, said)
            self._page({"type": "phase", "value": "listening"})

    async def _wait_for_him(self) -> None:
        """Somebody began talking just as she was about to answer him, and her answer waits.
        Once it's clear whose voice it is: his, and she gets all of it (_went_on); anybody
        else's, a sound too short to tell, or nothing made out in WAIT_FOR_HIM_S, and she
        says her answer at once."""
        logger.info("🎧 somebody's talking as she's about to answer → her answer waits")
        checks, until, why = self._his.checks, time.monotonic() + WAIT_FOR_HIM_S, "active mode ended"
        try:
            while self.on:
                checked = self._his.checks > checks   # (read first: see his_speech.py's _compare)
                if self._his.talking:   # it's him, going on
                    await self._went_on()
                    return
                if checked:
                    why = "it isn't him going on"
                    break
                if not self._his.hearing:
                    why = "it was too short to tell"
                    break
                if time.monotonic() >= until:
                    why = f"nothing made out in {WAIT_FOR_HIM_S:.1f}s"
                    break
                await asyncio.sleep(0.05)
            logger.info(f"🎧 {why} → she answers")
        finally:
            self._holding = False
            self._release_reply()

    async def _answer(self) -> None:
        while True:
            utterance = await self._utterances.get()
            try:
                await self._take(utterance)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"🎧 couldn't handle what he said: {e!r}")

    async def _take(self, utterance: Utterance) -> None:
        self._heard_at = time.monotonic()
        if not self._said:
            self._said_from = utterance.started or self._heard_at
        started = time.perf_counter()
        text = await transcribe(utterance.audio)
        took = time.perf_counter() - started
        if made_up(utterance.seconds, utterance.score, text):
            logger.info(f"🎧 dropped: {len(text.split())} words from {utterance.seconds:.1f}s of sound "
                        f"(voice {utterance.score:.2f}), made up by the transcriber")
            text = ""
        if any(c.isalpha() for c in text):
            self._said.append(text)
        if await self._goes_on(utterance, text):
            return   # he's going on: all of it then
        text, self._said = " ".join(self._said), []
        if not text:
            self._look(False)
            return
        why = self._for_her(text, self._said_from)
        if not why:
            logger.info(f"🎧 not for her ({len(text.split())} words, transcribed in {took:.1f}s)")
            self._overhear(text)
            self._page({"type": "heard", "value": "not for her"})
            return
        logger.info(f"🎧 for her ({why}; {len(text.split())} words, transcribed in {took:.1f}s)")
        self._why = why
        self._window_before = self._window_until
        self._window_until = time.monotonic() + self._window_s
        PC_LINK.note_he_spoke(self._said_from)   # ("did you see that?" looks back from here)
        if await self._take_turn(text):
            self._handed_over = self._phase() != "replying"
        else:
            self._why = ""
            self._overhear(text)

    async def _goes_on(self, utterance: Utterance, text: str) -> bool:
        """Is he going on? He gets a moment after he stops (longer when it sounds
        unfinished), and speech that began again gets the time to be made out as his."""
        wait = UNFINISHED_S if utterance.ended in ("other voice", "too long") or sounds_unfinished(text) else GRACE_S
        ended_at = utterance.started + utterance.seconds
        until, extended = ended_at + wait, False
        while True:
            if self._his.talking or not self._utterances.empty():
                return True
            now = time.monotonic()
            if now >= until:
                if extended or not self._his.went_on(utterance):
                    return False
                until, extended = now + MAKE_OUT_S, True
            await asyncio.sleep(0.05)

    def _overhear(self, text: str) -> None:
        self._overheard.append((time.monotonic(), text))
        self._look(False)
        try:
            self._log_overheard(text)
        except Exception as e:
            logger.warning(f"🎧 couldn't log what she overheard: {e!r}")

    def _for_her(self, text: str, spoke_at: float) -> str:
        """Why it's for her (a key of WHY); "" if it isn't. spoke_at: when he began saying it."""
        if spoke_at - self._woken_at < WOKEN_S:
            return "woken"
        if self._name().search(text):
            return "name"
        if spoke_at < self._window_until:
            return "talking"
        if text.rstrip(" \"'”’)").endswith("?"):
            return "question"
        if spoke_at - self._replied_at < FOLLOW_UP_S and len(text.split()) >= FOLLOW_UP_WORDS:
            return "follow-up"
        return ""

    @staticmethod
    def _name() -> re.Pattern:
        """Her name, also as speech-to-text may spell it ("Lolla")."""
        from app.persona import CONFIG   # late import: persona imports pipecat
        letters = [re.escape(c) + "+" for c in CONFIG.second_name.strip() or "Lola"]
        return re.compile(r"\b" + "".join(letters) + r"\b", re.I)

    def _look(self, at_him: bool) -> None:
        """The page shows her listening while he talks to her (the device always listens)."""
        if at_him != self._looking:
            self._looking = at_him
            self._page({"type": "phase", "value": "listening" if at_him else "idle"})

    # ---------- what she's told ----------

    def note_reply(self, reply: str) -> None:
        """Her answer to a turn, before it's spoken."""
        self._quiet = is_quiet(reply)
        if self._quiet:
            logger.info("🎧 she stays quiet")
            self._page({"type": "heard", "value": "stays quiet"})

    def take_aside(self) -> str:
        """A hidden note with his words: what she overheard since last time, and why this
        is for her."""
        now = time.monotonic()
        lines = [text for at, text in self._overheard if now - at < OVERHEARD_S]
        self._overheard.clear()
        why, self._why = self._why, ""
        aside = ""
        if self._cut_off:
            self._cut_off = False
            aside += "(He talked over your last answer, so you stopped partway: he may not have heard the rest.)\n\n"
        if lines:
            aside += ("(Overheard from Espen before this, not necessarily said to you: "
                      + " / ".join(lines) + ")\n\n")
        if why:
            aside += f"(Heard in active mode. {WHY[why]})\n\n"
        return aside

    def instructions(self) -> str:
        """For her notes, at the start of a conversation."""
        if not self.available:
            return ""
        return ("\n\n# Listening\n"
                "Usually you only hear Espen after he wakes you. When he asks you to stay active, stay with him "
                "or keep listening, use [stay active]: then you keep hearing him without a wake word. When he's "
                "done with that or asks you to stop, use [stop listening]."
                + ("\n" + self.situation() if self.on else ""))

    def situation(self) -> str:
        """What holds right now (she's told when it changes)."""
        if self.on:
            return ("You're in active mode: you hear what Espen says without a wake word. Talk with him as usual. "
                    "You may also hear what isn't for you (he talks to somebody else, or reacts to a game or a "
                    "video): when that's clear and you have nothing to add, your whole reply is just [quiet] (the "
                    "one tag that may stand alone), and nobody hears anything. When in doubt, answer: to him, "
                    "silence looks like you didn't hear him.")
        return "Active mode is over: you only hear Espen after he wakes you." if self._ever_on else ""


ACTIVE = ActiveMode()
