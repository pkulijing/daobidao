"""Configurable post-processing pipeline for offline and streaming output."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from daobidao.postprocess.casing_dict import (
    CasingDictManager,
    extract_hotword_casing,
)
from daobidao.postprocess.itn import normalize_chinese_numbers
from daobidao.postprocess.llm_polish import LLMPolishConfig, polish_text
from daobidao.postprocess.replacements import apply_replacements
from daobidao.postprocess.text_formatter import (
    _CANONICAL_CASING,
    clean_mixed_punctuation,
    compile_casing_pattern,
    format_cjk_latin_spacing,
    normalize_english_casing,
    remove_oral_fillers,
)


def normalize_hotwords_list(
    raw: list[str] | tuple[str, ...] | str | None,
) -> list[str]:
    """Normalize a list or comma/newline-separated string into unique hotwords."""
    if not raw:
        return []
    if isinstance(raw, str):
        parts = raw.replace("\n", ",").replace("，", ",").split(",")
    else:
        parts = []
        for item in raw:
            parts.extend(
                str(item).replace("\n", ",").replace("，", ",").split(",")
            )
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        cleaned = p.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


@dataclass
class PostProcessConfig:
    itn_enabled: bool = True
    cjk_latin_spacing: bool = True
    english_casing: bool = True
    online_casing_dict: bool = True
    remove_fillers: bool = False
    replacements: dict[str, str] = field(default_factory=dict)
    hotwords: list[str] = field(default_factory=list)
    llm_polish: LLMPolishConfig = field(default_factory=LLMPolishConfig)


class TextPostProcessor:
    """Applies configured text normalization, formatting, and optional LLM polish."""

    def __init__(
        self,
        config: PostProcessConfig | None = None,
        *,
        casing_manager: CasingDictManager | None = None,
    ):
        self.config = config or PostProcessConfig()
        self._casing_manager = casing_manager
        self._casing_cache: (
            tuple[int, dict[str, str], re.Pattern[str] | None] | None
        ) = None

    @classmethod
    def from_app_config(
        cls,
        config: dict | None,
        *,
        casing_manager: CasingDictManager | None = None,
    ) -> TextPostProcessor:
        cfg = config or {}
        pp = cfg.get("postprocess") or {}
        qwen = cfg.get("qwen3") or {}
        llm = cfg.get("llm_polish") or {}
        raw_repl = pp.get("replacements")
        replacements = dict(raw_repl) if isinstance(raw_repl, dict) else {}
        return cls(
            PostProcessConfig(
                itn_enabled=bool(pp.get("itn_enabled", True)),
                cjk_latin_spacing=bool(pp.get("cjk_latin_spacing", True)),
                english_casing=bool(pp.get("english_casing", True)),
                online_casing_dict=bool(pp.get("online_casing_dict", True)),
                remove_fillers=bool(pp.get("remove_fillers", False)),
                replacements=replacements,
                hotwords=normalize_hotwords_list(qwen.get("hotwords")),
                llm_polish=LLMPolishConfig.from_dict(llm),
            ),
            casing_manager=casing_manager,
        )

    def _get_casing_resources(
        self,
    ) -> tuple[dict[str, str], re.Pattern[str] | None]:
        use_online = (
            self._casing_manager is not None and self.config.online_casing_dict
        )
        mgr_version = (
            self._casing_manager.version
            if (use_online and self._casing_manager is not None)
            else 0
        )
        cached = self._casing_cache
        if cached is not None and cached[0] == mgr_version:
            return cached[1], cached[2]
        if self._casing_manager is not None:
            cmap = self._casing_manager.build_casing_map(
                _CANONICAL_CASING,
                hotwords=self.config.hotwords,
                include_online=use_online,
            )
        else:
            cmap = {
                **_CANONICAL_CASING,
                **extract_hotword_casing(self.config.hotwords),
            }
        pat = compile_casing_pattern(cmap.keys())
        self._casing_cache = (mgr_version, cmap, pat)
        return cmap, pat

    def _apply_rules(
        self,
        text: str,
        *,
        prev_char: str = "",
        allow_fillers: bool = True,
    ) -> str:
        out = text
        if self.config.replacements:
            out = apply_replacements(out, self.config.replacements)
        # Run English casing BEFORE ITN so e.g. "macos一二三" matches "macos"
        # before becoming "macos123".
        if self.config.english_casing:
            cmap, pat = self._get_casing_resources()
            out = normalize_english_casing(out, casing_map=cmap, pattern=pat)
        if self.config.itn_enabled:
            out = normalize_chinese_numbers(out)
        out = clean_mixed_punctuation(
            out, is_sentence_start=not bool(prev_char)
        )
        if self.config.cjk_latin_spacing:
            out = format_cjk_latin_spacing(out, prev_char=prev_char)
        if allow_fillers and self.config.remove_fillers:
            out = remove_oral_fillers(out)
        return out

    def process(self, text: str, *, allow_llm: bool = True) -> str:
        """Run the full offline post-processing pipeline on ``text``."""
        if not text:
            return text
        out = self._apply_rules(text, prev_char="", allow_fillers=True)
        if allow_llm and self.config.llm_polish.enabled:
            out = polish_text(
                out,
                self.config.llm_polish,
                hotwords=self.config.hotwords,
            )
        return out

    def process_stream_delta(
        self,
        prev_emitted: str,
        raw_delta: str,
        *,
        is_final: bool = False,
    ) -> str:
        """Format an append-only streaming delta without touching earlier text.

        Never calls LLM mid-stream to keep streaming fast and append-only.
        """
        if not raw_delta:
            return raw_delta
        return self._apply_rules(
            raw_delta,
            prev_char=prev_emitted[-2:] if prev_emitted else "",
            allow_fillers=not prev_emitted and is_final,
        )
