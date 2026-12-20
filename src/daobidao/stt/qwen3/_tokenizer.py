"""Thin wrapper over HuggingFace ``tokenizers`` library for Qwen3-ASR.

Qwen3-ASR's ``tokenizer/`` directory ships ``vocab.json`` + ``merges.txt`` +
``tokenizer_config.json`` but NO ``tokenizer.json`` (fast-tokenizer snapshot).
We assemble a standard ``tokenizer.json`` v1.0 payload in memory and load it
via ``Tokenizer.from_str(...)`` (calling ``.compile()`` on ``tokenizers>=1.0``)
so the wrapper works identically across both ``tokenizers 0.2x`` and ``1.0+``.
"""

from __future__ import annotations

import json
from pathlib import Path

from tokenizers import Tokenizer


class Qwen3Tokenizer:
    """Encode / decode text using Qwen3-ASR's byte-level BPE tokenizer."""

    def __init__(self, tokenizer_dir: Path):
        tokenizer_dir = Path(tokenizer_dir)
        vocab = tokenizer_dir / "vocab.json"
        merges = tokenizer_dir / "merges.txt"
        config_path = tokenizer_dir / "tokenizer_config.json"
        for path in (vocab, merges, config_path):
            if not path.exists():
                raise FileNotFoundError(f"Tokenizer file missing: {path}")

        config = json.loads(config_path.read_text(encoding="utf-8"))
        decoder_map = config.get("added_tokens_decoder", {})
        payload = _build_tokenizer_json(vocab, merges, decoder_map)
        tok = Tokenizer.from_str(json.dumps(payload))
        # tokenizers >= 1.0 separates mutable Tokenizer from CompiledTokenizer.
        if hasattr(tok, "compile"):
            tok = tok.compile()

        self._tokenizer = tok
        self._added_token_ids: set[int] = set()
        self._special_token_ids: set[int] = set()
        for tid_str, info in decoder_map.items():
            tid = int(tid_str)
            self._added_token_ids.add(tid)
            if info.get("special", False):
                self._special_token_ids.add(tid)

        # Commonly referenced token IDs (None if the vocab lacks them).
        self.eos_id = tok.token_to_id("<|im_end|>")
        self.pad_id = tok.token_to_id("<|endoftext|>")
        self.im_start_id = tok.token_to_id("<|im_start|>")
        self.audio_start_id = tok.token_to_id("<|audio_start|>")
        self.audio_end_id = tok.token_to_id("<|audio_end|>")
        self.audio_pad_id = tok.token_to_id("<|audio_pad|>")
        self.asr_text_id = tok.token_to_id("<asr_text>")

    # -------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------

    def encode(self, text: str) -> list[int]:
        """Encode text to token IDs (special tokens are honored)."""
        return self._tokenizer.encode(text).ids

    def decode(
        self,
        ids: list[int] | tuple[int, ...],
        skip_special_tokens: bool = True,
    ) -> str:
        """Decode token IDs back to a string.

        ``skip_special_tokens``: when True, drops the 41 tokens marked
        ``special=True`` in ``tokenizer_config.json`` (matches HF
        ``AutoTokenizer.decode(..., skip_special_tokens=True)``). Non-special
        added tokens such as ``<asr_text>`` are kept — strip those yourself at
        the ``_postprocess`` layer.
        """
        if skip_special_tokens:
            filtered = [i for i in ids if i not in self._special_token_ids]
        else:
            filtered = list(ids)
        return self._tokenizer.decode(filtered, skip_special_tokens=False)

    def token_to_id(self, token: str) -> int | None:
        return self._tokenizer.token_to_id(token)

    def id_to_token(self, token_id: int) -> str | None:
        return self._tokenizer.id_to_token(token_id)

    @property
    def vocab_size(self) -> int:
        return self._tokenizer.get_vocab_size()

    @property
    def special_token_ids(self) -> set[int]:
        """IDs of tokens marked ``special=True`` in tokenizer_config."""
        return set(self._special_token_ids)


def _build_tokenizer_json(
    vocab_path: Path,
    merges_path: Path,
    decoder_map: dict[str, dict],
) -> dict:
    """Assemble a standard HF ``tokenizer.json`` v1.0 dict."""
    vocab = json.loads(vocab_path.read_text(encoding="utf-8"))
    merges = [
        line
        for line in merges_path.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#version")
    ]
    added_tokens = [
        {
            "id": int(tid_str),
            "content": info["content"],
            "single_word": info.get("single_word", False),
            "lstrip": info.get("lstrip", False),
            "rstrip": info.get("rstrip", False),
            "normalized": info.get("normalized", False),
            "special": info.get("special", False),
        }
        for tid_str, info in sorted(
            decoder_map.items(), key=lambda item: int(item[0])
        )
    ]
    return {
        "version": "1.0",
        "truncation": None,
        "padding": None,
        "added_tokens": added_tokens,
        "normalizer": None,
        "pre_tokenizer": {
            "type": "ByteLevel",
            "add_prefix_space": False,
            "trim_offsets": True,
            "use_regex": True,
        },
        "post_processor": None,
        "decoder": {
            "type": "ByteLevel",
            "add_prefix_space": True,
            "trim_offsets": True,
            "use_regex": True,
        },
        "model": {
            "type": "BPE",
            "dropout": None,
            "unk_token": None,
            "continuing_subword_prefix": None,
            "end_of_word_suffix": None,
            "fuse_unk": False,
            "byte_fallback": False,
            "ignore_merges": False,
            "vocab": vocab,
            "merges": merges,
        },
    }


def build_qwen3_tokenizer(tokenizer_dir: Path) -> Qwen3Tokenizer:
    """Convenience constructor (parallels ``Qwen3Tokenizer(tokenizer_dir)``)."""
    return Qwen3Tokenizer(tokenizer_dir)
