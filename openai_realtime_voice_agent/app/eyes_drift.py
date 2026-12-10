"""Her eyes wandering while she talks: "[eyes C3]" in what she says.

She writes the tag in her reply (a square of her last picture, or a saved view). It's taken
out before anything is spoken or shown, and the camera turns there while she talks, so it
costs no waiting and no extra call (eyes.py: Eyes.drift). Her next turn then has that in the
middle of her picture. Other tags in square brackets pass through untouched.
"""

from __future__ import annotations

import re
from typing import Callable

TAG = re.compile(r"\[eyes\b([^\]\n]{0,40})\][ ]?", re.I)
START = "[eyes"
LONGEST = 48   # characters an unfinished tag is waited for, before it's taken as ordinary text


class DriftTags:
    """Takes the tags out of text that arrives in pieces (a tag may be split over several)."""

    def __init__(self, on_tag: Callable[[str], None]) -> None:
        self._on_tag = on_tag
        self._held = ""

    def _found(self, match: re.Match) -> str:
        self._on_tag(match.group(1).strip())
        return ""

    def feed(self, piece: str) -> str:
        """The next piece → what of it can be said now."""
        text = TAG.sub(self._found, self._held + piece)
        self._held = ""
        at = text.rfind("[")
        if at >= 0:
            tail = text[at:].lower()
            begun = START.startswith(tail) or (tail.startswith(START) and "]" not in tail and "\n" not in tail)
            if begun and len(tail) < LONGEST:   # (perhaps the start of a tag: wait for the rest)
                self._held, text = text[at:], text[:at]
        return text

    def end(self) -> str:
        """No more pieces: what was still held back."""
        held, self._held = self._held, ""
        return held
