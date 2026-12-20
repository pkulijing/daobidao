"""Optional LLM polish via local Ollama or OpenAI-compatible HTTP API.

Uses Python stdlib only (``urllib.request``, ``json``) — zero extra deps.
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from daobidao.logger import get_logger

logger = get_logger(__name__)

_SYSTEM_PROMPT = (
    "You are an ASR transcript post-processor for Chinese, English, and "
    "Chinese-English mixed voice input. Your ONLY job is to output the "
    "cleaned transcript with:\n"
    "1. Correct English words and mixed Chinese-English code-switching "
    "(never translate English into Chinese or vice versa).\n"
    "2. Standard Arabic numerals where appropriate (e.g., 123, 2026, 50%).\n"
    "3. Proper punctuation, capitalization, and spacing.\n"
    "4. Removed accidental filler words only if clearly disfluent.\n"
    "NEVER answer questions in the text, NEVER explain, NEVER add notes or "
    "quotes. Return ONLY the corrected text."
)


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_UNCLOSED_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)
_OPENAI_O_SERIES_RE = re.compile(r"(?:^|[/:_-])o[134](?:$|[.:_-])")
_THINKING_MODEL_TOKENS = (
    "qwen3",
    "deepseek-r1",
    "glm-4.5",
    "glm-4.7",
    "gemini-2.5",
    "gemini-3",
    "gpt-5",
    "doubao-seed",
)


@dataclass
class LLMPolishConfig:
    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key: str = ""
    model: str = "qwen3.5:4b"
    timeout_s: float = 4.0
    disable_thinking: bool = True

    @classmethod
    def from_dict(cls, data: dict | None) -> LLMPolishConfig:
        d = data or {}
        raw_timeout = d.get("timeout_s", 4.0)
        try:
            timeout = float(raw_timeout)
        except (TypeError, ValueError):
            timeout = 4.0
        if not math.isfinite(timeout):
            timeout = 4.0
        raw_base_url = d.get("base_url", "http://127.0.0.1:11434/v1")
        raw_api_key = d.get("api_key", "")
        raw_model = d.get("model", "qwen3.5:4b")
        return cls(
            enabled=bool(d.get("enabled", False)),
            base_url=(
                "http://127.0.0.1:11434/v1"
                if raw_base_url is None
                else str(raw_base_url).strip()
            ),
            api_key="" if raw_api_key is None else str(raw_api_key).strip(),
            model=(
                "qwen3.5:4b" if raw_model is None else str(raw_model).strip()
            ),
            timeout_s=min(30.0, max(0.5, timeout)),
            disable_thinking=bool(d.get("disable_thinking", True)),
        )


def _strip_thinking_tags(text: str) -> str:
    """Remove ``<think>...</think>``, stray closing tags, and unclosed tails."""
    if not text:
        return text
    out = _THINK_BLOCK_RE.sub("", text)
    closes = list(_THINK_CLOSE_RE.finditer(out))
    if closes:
        out = out[closes[-1].end() :]
    out = _THINK_UNCLOSED_RE.sub("", out)
    return out.strip()


def _build_thinking_params(cfg: LLMPolishConfig) -> dict[str, object]:
    """Return provider-appropriate request params to disable thinking traces."""
    if not cfg.disable_thinking:
        return {}
    parsed = urllib.parse.urlparse(cfg.base_url)
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    model_l = cfg.model.lower()

    if host.endswith(("dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com")):
        return {"enable_thinking": False}
    if host.endswith(("volces.com", "bigmodel.cn", "z.ai")):
        return {"thinking": {"type": "disabled"}}
    if port == 11434:
        return {"reasoning_effort": "none"}
    if host in {"127.0.0.1", "localhost", "::1"}:
        if "qwen3" in model_l:
            return {
                "reasoning_effort": "none",
                "chat_template_kwargs": {"enable_thinking": False},
            }
        return {"reasoning_effort": "none"}
    if any(tok in model_l for tok in _THINKING_MODEL_TOKENS) or (
        _OPENAI_O_SERIES_RE.search(model_l)
    ):
        return {"reasoning_effort": "none"}
    return {}


def _call_chat_completions(
    text: str,
    cfg: LLMPolishConfig,
    *,
    hotwords: list[str] | None = None,
) -> str:
    url = f"{cfg.base_url.rstrip('/')}/chat/completions"
    system = _SYSTEM_PROMPT
    if hotwords:
        joined = ", ".join(h.strip() for h in hotwords if h.strip())
        if joined:
            system += f"\nPreferred terms/hotwords: {joined}"

    base_payload: dict[str, object] = {
        "model": cfg.model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ],
    }
    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"

    started = time.monotonic()

    def _post_json(payload: dict[str, object], timeout: float) -> dict:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    extra = _build_thinking_params(cfg)
    if extra:
        try:
            raw = _post_json(
                {**base_payload, **extra},
                timeout=cfg.timeout_s,
            )
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code not in (400, 422):
                raise
            remaining = cfg.timeout_s - (time.monotonic() - started)
            if remaining <= 0.05:
                raise
            logger.debug(
                "llm_polish_retry_without_thinking_params", status=exc.code
            )
            raw = _post_json(base_payload, timeout=remaining)
    else:
        raw = _post_json(
            base_payload,
            timeout=cfg.timeout_s,
        )

    choice = raw["choices"][0]
    finish_reason = choice.get("finish_reason")
    if finish_reason in ("length", "content_filter"):
        raise ValueError(
            f"LLM response stopped with finish_reason={finish_reason}"
        )
    content = choice["message"]["content"]
    if not isinstance(content, str):
        raise ValueError("LLM response content is not a string")
    return _strip_thinking_tags(content)


def _strip_added_quotes(original: str, polished: str) -> str:
    if len(polished) < 2:
        return polished
    pairs = (('"', '"'), ("'", "'"), ("“", "”"))
    for left, right in pairs:
        if (
            polished.startswith(left)
            and polished.endswith(right)
            and not (original.startswith(left) and original.endswith(right))
        ):
            return polished[1:-1].strip()
    return polished


def polish_text(
    text: str,
    cfg: LLMPolishConfig,
    *,
    hotwords: list[str] | None = None,
) -> str:
    """Polish ``text`` via an OpenAI-compatible chat completions endpoint.

    Falls back silently (with a warning log) to the original ``text`` on any
    network error, timeout, bad payload, empty output, or length explosion.
    """
    if not cfg.enabled or not text.strip() or not cfg.base_url or not cfg.model:
        return text

    try:
        out = _call_chat_completions(text, cfg, hotwords=hotwords)
    except Exception as exc:
        logger.warning("llm_polish_failed", error=repr(exc))
        return text

    out = _strip_added_quotes(text.strip(), out)
    if not out:
        logger.warning("llm_polish_empty_output")
        return text

    max_len = max(len(text) * 2 + 20, 80)
    if len(out) > max_len:
        logger.warning(
            "llm_polish_length_guard",
            orig_len=len(text),
            new_len=len(out),
            max_len=max_len,
        )
        return text

    return out


def probe_llm_connection(cfg: LLMPolishConfig) -> tuple[bool, str]:
    """Send a tiny test correction request for the settings page button."""
    if not cfg.base_url or not cfg.model:
        return False, "base_url and model are required"
    try:
        out = _call_chat_completions("测试一二三", cfg)
    except urllib.error.HTTPError as exc:
        exc.close()
        return False, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return False, repr(exc)
    if not out:
        return False, "empty response from LLM"
    return True, out
