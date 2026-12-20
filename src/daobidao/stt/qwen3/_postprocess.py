"""Clean the decoded string produced by Qwen3-ASR's decoder.

The model is trained to emit:

    <asr_text>{transcript}<|im_end|>

but the tokenizer's ``decode(skip_special_tokens=True)`` keeps the literal
``<asr_text>`` (non-special added token) and drops ``<|im_end|>``. Occasional
runs still trail ``<|endoftext|>`` or leave a stray ``<asr_text>`` at the
start. This module extracts the transcript payload and trims whitespace.
"""

from __future__ import annotations

import re

_ASR_START = "<asr_text>"
_SPECIAL_TAG_RE = re.compile(r"<\|[a-zA-Z0-9_]+\|>")


def parse_asr_output(raw_text: str) -> str:
    """Extract the transcript from a decoded ASR output string.

    Accepts variations:
    - ``<asr_text>hello world`` → ``"hello world"``
    - ``<asr_text>hello<|im_end|>`` → ``"hello"``
    - ``hello<|endoftext|>`` (no marker) → ``"hello"``
    - ``"  hello  "`` → ``"hello"``

    Never raises; returns ``""`` for empty / whitespace-only input.
    """
    if not raw_text:
        return ""

    text = raw_text
    # Keep only the substring after the last <asr_text> marker (if present).
    marker_idx = text.rfind(_ASR_START)
    if marker_idx >= 0:
        text = text[marker_idx + len(_ASR_START) :]

    # Strip any leftover <|...|> chat / special tokens that the tokenizer
    # didn't filter (shouldn't happen under skip_special_tokens=True, but we
    # defend against future tokenizer changes).
    text = _SPECIAL_TAG_RE.sub("", text)

    # Also scrub any stray <asr_text> occurrences left in the middle.
    text = text.replace(_ASR_START, "")

    return text.strip()


def is_repetition_loop(token_ids: list[int]) -> bool:
    """Detect greedy decode repetition loops on the trailing token window.

    Returns True when the same single token repeats >= 8 times consecutively
    or any 2..4-token n-gram repeats >= 5 times consecutively.
    """
    n = len(token_ids)
    if n >= 8 and len(set(token_ids[-8:])) == 1:
        return True
    for k in (2, 3, 4):
        need = k * 5
        if n >= need:
            pattern = token_ids[-k:]
            if all(
                token_ids[n - (i + 1) * k : n - i * k] == pattern
                for i in range(1, 5)
            ):
                return True
    return False


_HOTWORD_SPLIT_RE = re.compile(r"[,，、;；\s.。!?！？]+")


def is_hotword_echo(text: str, hotwords: list[str] | tuple[str, ...]) -> bool:
    """Return True if ``text`` is just echoing back >= 3 prompt hotwords.

    Belt-and-suspenders guard against hotword leakage on silence or noise.
    """
    if not text or not hotwords:
        return False
    clean_hw = [h.strip().lower() for h in hotwords if h.strip()]
    if len(clean_hw) < 3:
        return False

    norm_text = re.sub(
        r"[\s,，、;；.。!?！？]+", " ", text.strip().lower()
    ).strip()
    if not norm_text:
        return False

    # Check exact/prefix match against >= 3 ordered hotwords joined by space
    for count in range(3, len(clean_hw) + 1):
        prefix = " ".join(clean_hw[:count])
        prefix_norm = re.sub(r"[\s,，、;；.。!?！？]+", " ", prefix).strip()
        if norm_text == prefix_norm:
            return True

    # Also catch comma-separated lists matching solely hotword tokens (>= 3)
    tokens = [t for t in _HOTWORD_SPLIT_RE.split(text.strip().lower()) if t]
    hw_tokens = {t for h in clean_hw for t in _HOTWORD_SPLIT_RE.split(h) if t}
    return (
        len(tokens) >= 3
        and all(t in hw_tokens for t in tokens)
        and (sum(1 for h in clean_hw if h in norm_text) >= 3)
    )
