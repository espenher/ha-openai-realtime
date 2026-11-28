"""Speech to text for one utterance, with OpenAI's transcription API.

Active mode uses this instead of the realtime session: it knows itself where an
utterance begins and ends, and only Espen's own speech is sent.

gpt-4o-transcribe sometimes answers a short English clip in another language, even
with the language set: it translates it ("why pastel?" came back as Irish "Cén fáth
pastel?"). Two things keep it in English:
  - PROMPT tells it what kind of speech to expect (OpenAI's own way to steer it).
  - When the language is English and a transcript doesn't look English
    (looks_foreign), the clip is sent once more to whisper-1, which keeps to the
    language it's given.
"""

from __future__ import annotations

import io
import logging
import os
import re
import wave

import aiohttp
import numpy as np

logger = logging.getLogger(__name__)

URL = "https://api.openai.com/v1/audio/transcriptions"
TIMEOUT_S = 15
# The realtime session's own transcription model isn't offered here.
NOT_HERE = {"gpt-realtime-whisper": "gpt-4o-transcribe"}
# Asked again when a transcript doesn't come back in the right language.
SECOND_OPINION = "whisper-1"

# What the speech is, and words it's likely to contain. Used only when the language
# is English. Add names here when she keeps mishearing them.
PROMPT = ("Espen is speaking English, casually, to Lola, his assistant at home. He talks about "
          "lights and scenes (Bright, Evening, Cosy, Movie, Night, Pastel, Sunset, Northern lights, "
          "Ocean, Cotton candy, Spring, Galaxy; the hallway, the floor lamp, the sofa strip, Digtrio, "
          "Patrick, Ball), games, food and his day.")

# Words nearly every English sentence of three words or more has at least one of.
ENGLISH = set("""
a an the i i'm i've i'll i'd me my mine you you're your it it's its is are was were be been am
he she they we us our them his her this that that's these those there here what what's who how
why when where which do does did don't doesn't didn't can can't could would will won't should
to of in on at for with from by up down out off about into over just so and or but not no yes
yeah yep nope ok okay oh hey hi please thanks thank lola now then too very really go going get
got make like want need know think see look let's have has had some any all more one two
""".split())
# Letters English doesn't use (Norwegian æøå are fine: names like Bjølsen come up).
NOT_ENGLISH_LETTERS = re.compile(r"[^\x00-\x7fæøåÆØÅ’‘“”–—…]")


def looks_foreign(text: str) -> bool:
    """True if an English transcript is probably in another language."""
    if NOT_ENGLISH_LETTERS.search(text):
        return True
    words = re.findall(r"[a-z']+", text.lower())
    return len(words) >= 3 and not any(w in ENGLISH for w in words)


def _model() -> str:
    chosen = os.environ.get("TRANSCRIPTION_MODEL", "").strip() or "gpt-4o-transcribe"
    if chosen == "custom":
        chosen = os.environ.get("TRANSCRIPTION_MODEL_CUSTOM", "").strip() or "gpt-4o-transcribe"
    return NOT_HERE.get(chosen, chosen)


def wav_bytes(audio: np.ndarray, rate: int) -> bytes:
    file = io.BytesIO()
    with wave.open(file, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
    return file.getvalue()


async def _ask(wav: bytes, model: str, language: str) -> str:
    """One request to OpenAI; "" if it fails."""
    form = aiohttp.FormData()
    form.add_field("file", wav, filename="speech.wav", content_type="audio/wav")
    form.add_field("model", model)
    form.add_field("response_format", "json")
    if language:
        form.add_field("language", language)
    if language == "en":
        form.add_field("prompt", PROMPT)
    headers = {"Authorization": f"Bearer {os.environ.get('OPENAI_API_KEY', '')}"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as http:
            async with http.post(URL, data=form, headers=headers) as r:
                if r.status != 200:
                    logger.warning(f"🎧 transcription failed ({model}): HTTP {r.status} {(await r.text())[:200]}")
                    return ""
                return str((await r.json()).get("text", "")).strip()
    except Exception as e:
        logger.warning(f"🎧 transcription failed ({model}): {e!r}")
        return ""


async def transcribe(audio: np.ndarray, rate: int = 16000) -> str:
    """What's said in it; "" if nothing could be made out (or OpenAI couldn't be reached)."""
    wav = wav_bytes(audio, rate)
    language = os.environ.get("TRANSCRIPTION_LANGUAGE", "").strip().lower()
    model = _model()
    text = await _ask(wav, model, language)
    if language == "en" and model != SECOND_OPINION and text and looks_foreign(text):
        logger.info(f"🎧 the transcript didn't look English → asking {SECOND_OPINION} too")
        second = await _ask(wav, SECOND_OPINION, language)
        if second:
            text = second
    return text
