"""Build the chat-template prompt that Qwen3-ASR's decoder expects.

Derived from ``tokenizer/chat_template.json`` plus audio token expansion.
The ``<|audio_pad|>`` placeholder in the template appears once, but at
inference time it is expanded to ``audio_token_count`` copies so that the
decoder has one position per audio frame emitted by the encoder.

Final prompt shape:

    <|im_start|>system
    {system_prompt}<|im_end|>
    <|im_start|>user
    <|audio_start|>{<|audio_pad|> * N}<|audio_end|><|im_end|>
    <|im_start|>assistant

The assistant role is left open (``add_generation_prompt=true``) so the
model can emit ``<asr_text>{transcript}<|im_end|>``. The optional
``system_prompt`` slot holds comma-separated hotwords / context terms.
"""

from __future__ import annotations

AUDIO_START = "<|audio_start|>"
AUDIO_END = "<|audio_end|>"
AUDIO_PAD = "<|audio_pad|>"
IM_START = "<|im_start|>"
IM_END = "<|im_end|>"

VALID_LANGUAGE_MODES: tuple[str, ...] = ("mixed", "auto", "zh", "en")
LANGUAGE_MODE_PREFIX: dict[str, str] = {
    "zh": "language Chinese<asr_text>",
    "en": "language English<asr_text>",
}


def format_hotwords_prompt(
    hotwords: list[str] | tuple[str, ...] | str | None,
    *,
    max_items: int = 50,
    max_chars: int = 400,
) -> str:
    """Format hotwords into Qwen3-ASR's plain comma-separated context string.

    Uses bare terms only (no natural-language instructions, which empirically
    degrade code-switching recall on Qwen3-ASR int8).
    """
    if not hotwords:
        return ""
    if isinstance(hotwords, str):
        raw_items = hotwords.replace("\n", ",").replace("，", ",").split(",")
    else:
        raw_items = []
        for item in hotwords:
            raw_items.extend(
                str(item).replace("\n", ",").replace("，", ",").split(",")
            )

    seen: set[str] = set()
    kept: list[str] = []
    cur_len = 0
    for item in raw_items:
        term = item.strip()
        if not term:
            continue
        key = term.lower()
        if key in seen:
            continue
        added_len = len(term) + (2 if kept else 0)
        if len(kept) >= max_items or cur_len + added_len > max_chars:
            break
        seen.add(key)
        kept.append(term)
        cur_len += added_len

    return ", ".join(kept)


def build_prompt(
    audio_token_count: int,
    system_prompt: str = "",
) -> str:
    """Render the full chat-template prompt.

    Parameters
    ----------
    audio_token_count:
        Number of ``<|audio_pad|>`` positions, equal to the encoder's
        audio-token output length ``A`` (``audio_features.shape[1]``).
    system_prompt:
        Free-form system message. Default empty string reproduces the
        plain ASR template. Hotword context terms go here.
    """
    if audio_token_count < 1:
        raise ValueError(
            f"audio_token_count must be >= 1, got {audio_token_count}"
        )

    system = f"{IM_START}system\n{system_prompt}{IM_END}\n"
    audio_section = f"{AUDIO_START}{AUDIO_PAD * audio_token_count}{AUDIO_END}"
    user = f"{IM_START}user\n{audio_section}{IM_END}\n"
    assistant_open = f"{IM_START}assistant\n"

    return system + user + assistant_open
