"""Cloud ASR backend supporting DashScope and OpenAI-compatible endpoints.

Uses Python stdlib only (``urllib.request``, ``json``, ``wave``, ``base64``) —
zero extra dependencies.

Supports three wire protocols (auto-detected by ``base_url`` / ``model``):
  1. ``chat_completions`` (``POST {base_url}/chat/completions``, JSON with
     ``input_audio``) — used by DashScope ``qwen3-asr-flash`` and multimodal
     chat-audio models.
  2. ``dashscope_native`` (``POST .../api/v1/services/aigc/multimodal-generation/generation``,
     JSON with ``input.messages`` and ``parameters``) — used by DashScope
     ``qwen-audio-4-asr``, ``qwen-audio-3.x-asr-flash``, and native endpoints.
  3. ``audio_transcriptions`` (``POST {base_url}/audio/transcriptions``,
     ``multipart/form-data``) — used by OpenAI, Groq, SiliconFlow, etc.
"""

from __future__ import annotations

import base64
import io
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from dataclasses import dataclass, field
from typing import ClassVar

from daobidao.logger import get_logger
from daobidao.postprocess.pipeline import normalize_hotwords_list
from daobidao.stt.base import BaseSTT

logger = get_logger(__name__)

DEFAULT_CLOUD_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_CLOUD_MODEL = "qwen3-asr-flash"
DEFAULT_CLOUD_TIMEOUT_S = 15.0
VALID_API_STYLES: tuple[str, ...] = (
    "auto",
    "chat_completions",
    "dashscope_native",
    "audio_transcriptions",
)
_VALID_LANGUAGE_MODES: tuple[str, ...] = ("mixed", "auto", "zh", "en")
_MIN_AUDIO_SEC = 0.1
_DASHSCOPE_NATIVE_SUFFIX = "/services/aigc/multimodal-generation/generation"
_DASHSCOPE_NATIVE_PATH = f"/api/v1{_DASHSCOPE_NATIVE_SUFFIX}"
_DASHSCOPE_NATIVE_MODEL_PREFIXES: tuple[str, ...] = (
    "qwen-audio-4-",
    "qwen-audio-3.",
)
_DASHSCOPE_EXACT_HOSTS: tuple[str, ...] = (
    "dashscope.aliyuncs.com",
    "dashscope-intl.aliyuncs.com",
)
_CHAT_AUDIO_MODEL_TOKENS: tuple[str, ...] = (
    "qwen3-asr",
    "qwen-audio",
    "qwen2-audio",
    "qwen2.5-omni",
    "qwen3-omni",
    "audio-preview",
    "gemini",
)
_QWEN_ASR_CHAT_TOKENS: tuple[str, ...] = (
    "qwen3-asr",
    "qwen-audio",
    "qwen2-audio",
)


_DASHSCOPE_HOST_SUBDOMAINS: tuple[str, ...] = (
    ".dashscope.aliyuncs.com",
    ".dashscope-intl.aliyuncs.com",
    ".maas.aliyuncs.com",
)


def _is_dashscope_host(host: str) -> bool:
    return host in _DASHSCOPE_EXACT_HOSTS or host.endswith(
        _DASHSCOPE_HOST_SUBDOMAINS
    )


def _is_dashscope_native_model(model: str) -> bool:
    return model.lower().startswith(_DASHSCOPE_NATIVE_MODEL_PREFIXES)


def _build_dashscope_native_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith(_DASHSCOPE_NATIVE_SUFFIX):
        return base
    for suffix in ("/compatible-mode/v1", "/api/v1"):
        if base.endswith(suffix):
            return f"{base[: -len(suffix)]}{_DASHSCOPE_NATIVE_PATH}"
    return f"{base}{_DASHSCOPE_NATIVE_PATH}"


class CloudHTTPError(RuntimeError):
    """HTTP error raised by a cloud ASR endpoint with formatted detail."""

    def __init__(self, status_code: int, reason: str, raw_body: bytes = b""):
        self.status_code = status_code
        self.reason = reason
        super().__init__(
            _format_http_error_parts(status_code, reason, raw_body)
        )


@dataclass
class CloudASRConfig:
    """Configuration for the cloud ASR backend."""

    base_url: str = DEFAULT_CLOUD_BASE_URL
    api_key: str = ""
    model: str = DEFAULT_CLOUD_MODEL
    timeout_s: float = DEFAULT_CLOUD_TIMEOUT_S
    api_style: str = "auto"
    language_mode: str = "mixed"
    hotwords: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict | None) -> CloudASRConfig:
        d = data or {}
        raw_timeout = d.get("timeout_s", DEFAULT_CLOUD_TIMEOUT_S)
        try:
            timeout = float(raw_timeout)
        except (TypeError, ValueError):
            timeout = DEFAULT_CLOUD_TIMEOUT_S
        if not math.isfinite(timeout):
            timeout = DEFAULT_CLOUD_TIMEOUT_S

        raw_base_url = d.get("base_url", DEFAULT_CLOUD_BASE_URL)
        raw_api_key = d.get("api_key", "")
        raw_model = d.get("model", DEFAULT_CLOUD_MODEL)
        raw_style = d.get("api_style", "auto")
        raw_lang = d.get("language_mode", "mixed")

        style = "auto" if raw_style is None else str(raw_style).strip().lower()
        if style not in VALID_API_STYLES:
            style = "auto"

        lang = "mixed" if raw_lang is None else str(raw_lang).strip().lower()
        if lang not in _VALID_LANGUAGE_MODES:
            lang = "mixed"

        return cls(
            base_url=(
                DEFAULT_CLOUD_BASE_URL
                if raw_base_url is None
                else str(raw_base_url).strip()
            ),
            api_key="" if raw_api_key is None else str(raw_api_key).strip(),
            model=(
                DEFAULT_CLOUD_MODEL
                if raw_model is None
                else str(raw_model).strip()
            ),
            timeout_s=min(120.0, max(1.0, timeout)),
            api_style=style,
            language_mode=lang,
            hotwords=normalize_hotwords_list(d.get("hotwords")),
        )


def _resolve_api_style_and_url(cfg: CloudASRConfig) -> tuple[str, str]:
    """Return ``(api_style, endpoint_url)`` for ``cfg``."""
    base = cfg.base_url.strip().rstrip("/")
    model = cfg.model.strip()
    if not base or not model:
        raise ValueError("base_url and model are required")

    if base.endswith(_DASHSCOPE_NATIVE_SUFFIX):
        return "dashscope_native", base
    if base.endswith("/chat/completions"):
        return "chat_completions", base
    if base.endswith("/audio/transcriptions"):
        return "audio_transcriptions", base
    if cfg.api_style == "dashscope_native":
        return "dashscope_native", _build_dashscope_native_url(base)
    if cfg.api_style == "chat_completions":
        return "chat_completions", f"{base}/chat/completions"
    if cfg.api_style == "audio_transcriptions":
        return "audio_transcriptions", f"{base}/audio/transcriptions"

    host = (urllib.parse.urlparse(base).hostname or "").lower()
    model_l = model.lower()
    if _is_dashscope_host(host) and (
        base.endswith("/api/v1") or _is_dashscope_native_model(model_l)
    ):
        return "dashscope_native", _build_dashscope_native_url(base)
    if _is_dashscope_native_model(model_l) and base.endswith(
        ("/compatible-mode/v1", "/api/v1")
    ):
        return "dashscope_native", _build_dashscope_native_url(base)
    if _is_dashscope_host(host) or any(
        tok in model_l for tok in _CHAT_AUDIO_MODEL_TOKENS
    ):
        return "chat_completions", f"{base}/chat/completions"
    return "audio_transcriptions", f"{base}/audio/transcriptions"


def _format_http_error_parts(
    status_code: int, reason: str, raw_bytes: bytes
) -> str:
    """Format HTTP status, reason, and a short detail snippet from raw body."""
    detail = ""
    if raw_bytes:
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(text)
        except ValueError:
            detail = text[:200]
        else:
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict) and err.get("message"):
                    detail = str(err["message"]).strip()[:200]
                elif parsed.get("message"):
                    detail = str(parsed["message"]).strip()[:200]
                else:
                    detail = text[:200]
            else:
                detail = text[:200]

    base = f"HTTP {status_code}: {reason}"
    return f"{base} - {detail}" if detail else base


def _read_and_close_http_error(exc: urllib.error.HTTPError) -> bytes:
    """Read up to 1024 bytes from an ``HTTPError`` and always close it."""
    try:
        return exc.read(1024) or b""
    except Exception:
        return b""
    finally:
        exc.close()


def _format_http_error(exc: urllib.error.HTTPError) -> str:
    """Format an ``HTTPError`` with a short detail snippet when available."""
    raw_bytes = _read_and_close_http_error(exc)
    return _format_http_error_parts(exc.code, exc.reason, raw_bytes)


def _http_error_to_cloud_error(exc: urllib.error.HTTPError) -> CloudHTTPError:
    """Read and close ``exc`` once, returning a ``CloudHTTPError``."""
    raw_bytes = _read_and_close_http_error(exc)
    return CloudHTTPError(exc.code, exc.reason, raw_bytes)


def _is_dashscope_no_words_error(raw_bytes: bytes) -> bool:
    """Return True when DashScope native reports silence (no words)."""
    if not raw_bytes:
        return False
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    msg = str(parsed.get("message") or "").upper()
    code = str(parsed.get("code") or "").upper()
    return "ASR_RESPONSE_HAVE_NO_WORDS" in msg or "NO_WORDS" in code


def _wav_duration_seconds(wav_data: bytes) -> float | None:
    """Return WAV duration in seconds, or ``None`` if header cannot be parsed."""
    try:
        with wave.open(io.BytesIO(wav_data), "rb") as wf:
            framerate = wf.getframerate()
            if framerate <= 0:
                return None
            return wf.getnframes() / framerate
    except (wave.Error, EOFError):
        return None


def _wav_sample_rate(wav_data: bytes, default: int = 16000) -> int:
    """Return WAV sample rate in Hz, or ``default`` if header is unreadable."""
    try:
        with wave.open(io.BytesIO(wav_data), "rb") as wf:
            rate = wf.getframerate()
            return rate if rate > 0 else default
    except (wave.Error, EOFError):
        return default


def _extract_chat_content(raw: dict) -> str:
    """Extract transcription text from a chat completions JSON response."""
    if not isinstance(raw, dict):
        raise ValueError("unexpected chat completions response type")
    choices = raw.get("choices") or []
    if not isinstance(choices, list) or not choices:
        raise ValueError("empty choices in cloud ASR response")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise ValueError("unexpected choice entry in cloud ASR response")
    finish_reason = choice.get("finish_reason")
    if finish_reason in ("length", "content_filter"):
        raise ValueError(
            f"cloud ASR response stopped with finish_reason={finish_reason}"
        )
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        raise ValueError("unexpected message entry in cloud ASR response")
    content = message.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        return "".join(parts).strip()
    raise ValueError("unexpected content type in cloud ASR response")


def _transcribe_chat_completions(
    wav_data: bytes, url: str, cfg: CloudASRConfig
) -> str:
    b64 = base64.b64encode(wav_data).decode("ascii")
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    model_l = cfg.model.lower()
    is_qwen_asr_chat = _is_dashscope_host(host) or any(
        tok in model_l for tok in _QWEN_ASR_CHAT_TOKENS
    )

    if is_qwen_asr_chat:
        messages: list[dict[str, object]] = []
        if cfg.hotwords:
            messages.append(
                {
                    "role": "system",
                    "content": [
                        {"type": "text", "text": ", ".join(cfg.hotwords)}
                    ],
                }
            )
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": f"data:audio/wav;base64,{b64}"},
                    }
                ],
            }
        )
        base_payload: dict[str, object] = {
            "model": cfg.model,
            "stream": False,
            "messages": messages,
        }
        extra: dict[str, object] = (
            {"asr_options": {"language": cfg.language_mode}}
            if cfg.language_mode in ("zh", "en")
            else {}
        )
    else:
        sys_parts = [
            (
                "Transcribe the speech accurately. "
                "Output ONLY the transcription text."
            )
        ]
        if cfg.language_mode in ("zh", "en"):
            sys_parts.append(f"Primary language: {cfg.language_mode}.")
        if cfg.hotwords:
            sys_parts.append(
                f"Preferred terms/hotwords: {', '.join(cfg.hotwords)}."
            )
        messages = [
            {"role": "system", "content": " ".join(sys_parts)},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Transcribe this audio."},
                    {
                        "type": "input_audio",
                        "input_audio": {"data": b64, "format": "wav"},
                    },
                ],
            },
        ]
        base_payload = {
            "model": cfg.model,
            "temperature": 0.0,
            "stream": False,
            "messages": messages,
        }
        extra = {}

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

    if extra:
        try:
            raw = _post_json({**base_payload, **extra}, timeout=cfg.timeout_s)
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 422):
                raise
            remaining = cfg.timeout_s - (time.monotonic() - started)
            if remaining <= 0.05:
                raise
            exc.close()
            logger.debug("cloud_asr_retry_without_asr_options", status=exc.code)
            raw = _post_json(base_payload, timeout=remaining)
    else:
        raw = _post_json(base_payload, timeout=cfg.timeout_s)

    return _extract_chat_content(raw)


def _encode_multipart(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, str, bytes]],
) -> tuple[bytes, str]:
    """Encode ``multipart/form-data`` request body using stdlib only."""
    boundary = f"----daobidao{uuid.uuid4().hex}"
    boundary_b = boundary.encode("ascii")
    chunks: list[bytes] = []

    for name, value in fields:
        chunks.append(b"--" + boundary_b + b"\r\n")
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        chunks.append(value.encode("utf-8") + b"\r\n")

    for name, filename, content_type, data in files:
        chunks.append(b"--" + boundary_b + b"\r\n")
        chunks.append(
            (
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode()
        )
        chunks.append(data + b"\r\n")

    chunks.append(b"--" + boundary_b + b"--\r\n")
    content_type_header = f"multipart/form-data; boundary={boundary}"
    return b"".join(chunks), content_type_header


def _transcribe_audio_endpoint(
    wav_data: bytes, url: str, cfg: CloudASRConfig
) -> str:
    fields: list[tuple[str, str]] = [
        ("model", cfg.model),
        ("response_format", "json"),
    ]
    if cfg.language_mode in ("zh", "en"):
        fields.append(("language", cfg.language_mode))
    if cfg.hotwords:
        fields.append(("prompt", ", ".join(cfg.hotwords)))

    body, content_type = _encode_multipart(
        fields,
        [("file", "audio.wav", "audio/wav", wav_data)],
    )
    headers = {"Content-Type": content_type}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"

    req = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=cfg.timeout_s) as resp:
        text = resp.read().decode("utf-8")

    try:
        data = json.loads(text)
    except ValueError:
        return text.strip()

    if isinstance(data, dict):
        if "text" in data:
            return str(data["text"] or "").strip()
        if "choices" in data:
            return _extract_chat_content(data)
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            raise ValueError(str(err["message"]).strip()[:200])
        if data.get("message"):
            raise ValueError(str(data["message"]).strip()[:200])
        raise ValueError("missing text/choices in cloud ASR JSON response")
    raise ValueError("unexpected JSON response from cloud ASR endpoint")


def _extract_dashscope_native_content(raw: dict) -> str:
    """Extract transcription text from a DashScope native JSON response."""
    if not isinstance(raw, dict):
        raise ValueError("unexpected dashscope native response type")

    saw_text_str = False

    top_text = raw.get("text")
    if isinstance(top_text, str):
        saw_text_str = True
        if top_text.strip():
            return top_text.strip()

    sentence = raw.get("sentence")
    if isinstance(sentence, dict):
        sent_text = sentence.get("text")
        if isinstance(sent_text, str):
            saw_text_str = True
            if sent_text.strip():
                return sent_text.strip()

    output = raw.get("output")
    if output is not None:
        if not isinstance(output, dict):
            raise ValueError(
                "unexpected output type in dashscope native response"
            )
        if "choices" in output:
            return _extract_chat_content(output)
        out_text = output.get("text")
        if isinstance(out_text, str):
            saw_text_str = True
            if out_text.strip():
                return out_text.strip()
        out_sentence = output.get("sentence")
        if isinstance(out_sentence, dict):
            os_text = out_sentence.get("text")
            if isinstance(os_text, str):
                saw_text_str = True
                if os_text.strip():
                    return os_text.strip()

    if saw_text_str:
        return ""
    raise ValueError("missing transcription text in dashscope native response")


def _transcribe_dashscope_native(
    wav_data: bytes, url: str, cfg: CloudASRConfig
) -> str:
    b64 = base64.b64encode(wav_data).decode("ascii")
    messages: list[dict[str, object]] = []
    if cfg.hotwords:
        messages.append(
            {"role": "system", "content": [{"text": ", ".join(cfg.hotwords)}]}
        )
    messages.append(
        {
            "role": "user",
            "content": [{"audio": f"data:audio/wav;base64,{b64}"}],
        }
    )
    base_params: dict[str, object] = {
        "format": "wav",
        "sample_rate": _wav_sample_rate(wav_data),
    }
    has_asr_options = cfg.language_mode in ("zh", "en")
    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"

    started = time.monotonic()

    def _post_json(params: dict[str, object], timeout: float) -> dict:
        payload: dict[str, object] = {
            "model": cfg.model,
            "input": {"messages": messages},
            "parameters": params,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    if has_asr_options:
        params_with_opts = {
            **base_params,
            "asr_options": {"language": cfg.language_mode},
        }
        try:
            raw = _post_json(params_with_opts, timeout=cfg.timeout_s)
        except urllib.error.HTTPError as exc:
            raw_err = _read_and_close_http_error(exc)
            if exc.code == 400 and _is_dashscope_no_words_error(raw_err):
                return ""
            if exc.code not in (400, 422):
                raise CloudHTTPError(exc.code, exc.reason, raw_err) from exc
            remaining = cfg.timeout_s - (time.monotonic() - started)
            if remaining <= 0.05:
                raise CloudHTTPError(exc.code, exc.reason, raw_err) from exc
            logger.debug(
                "cloud_asr_native_retry_without_asr_options",
                status=exc.code,
            )
            try:
                raw = _post_json(base_params, timeout=remaining)
            except urllib.error.HTTPError as retry_exc:
                retry_err = _read_and_close_http_error(retry_exc)
                if retry_exc.code == 400 and _is_dashscope_no_words_error(
                    retry_err
                ):
                    return ""
                raise CloudHTTPError(
                    retry_exc.code, retry_exc.reason, retry_err
                ) from retry_exc
    else:
        try:
            raw = _post_json(base_params, timeout=cfg.timeout_s)
        except urllib.error.HTTPError as exc:
            raw_err = _read_and_close_http_error(exc)
            if exc.code == 400 and _is_dashscope_no_words_error(raw_err):
                return ""
            raise CloudHTTPError(exc.code, exc.reason, raw_err) from exc

    return _extract_dashscope_native_content(raw)


def _transcribe_wav(wav_data: bytes, cfg: CloudASRConfig) -> tuple[str, str]:
    """Dispatch transcription and return ``(text, resolved_style)``."""
    style, url = _resolve_api_style_and_url(cfg)
    if style == "dashscope_native":
        text = _transcribe_dashscope_native(wav_data, url, cfg)
    elif style == "chat_completions":
        text = _transcribe_chat_completions(wav_data, url, cfg)
    else:
        text = _transcribe_audio_endpoint(wav_data, url, cfg)
    return text, style


def _make_probe_wav(duration_s: float = 0.4, sample_rate: int = 16000) -> bytes:
    """Create a valid 16 kHz 16-bit mono PCM silence WAV for probing."""
    n_frames = int(sample_rate * duration_s)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return buf.getvalue()


class CloudASRSTT(BaseSTT):
    """Cloud ASR backend using DashScope or OpenAI-compatible HTTP APIs."""

    supports_streaming: ClassVar[bool] = False
    engine_name: ClassVar[str] = "cloud"

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_CLOUD_BASE_URL,
        api_key: str = "",
        model: str = DEFAULT_CLOUD_MODEL,
        timeout_s: float = DEFAULT_CLOUD_TIMEOUT_S,
        api_style: str = "auto",
        language_mode: str = "mixed",
        hotwords: list[str] | tuple[str, ...] | str = (),
    ):
        self.config = CloudASRConfig.from_dict(
            {
                "base_url": base_url,
                "api_key": api_key,
                "model": model,
                "timeout_s": timeout_s,
                "api_style": api_style,
                "language_mode": language_mode,
                "hotwords": hotwords,
            }
        )

    @classmethod
    def from_dict(cls, data: dict | None) -> CloudASRSTT:
        cfg = CloudASRConfig.from_dict(data)
        return cls(
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            model=cfg.model,
            timeout_s=cfg.timeout_s,
            api_style=cfg.api_style,
            language_mode=cfg.language_mode,
            hotwords=cfg.hotwords,
        )

    def configure(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout_s: float | None = None,
        api_style: str | None = None,
        language_mode: str | None = None,
        hotwords: list[str] | tuple[str, ...] | str | None = None,
    ) -> None:
        """Hot-update cloud ASR settings without recreating the backend."""
        cur = self.config
        merged: dict[str, object] = {
            "base_url": cur.base_url if base_url is None else base_url,
            "api_key": cur.api_key if api_key is None else api_key,
            "model": cur.model if model is None else model,
            "timeout_s": cur.timeout_s if timeout_s is None else timeout_s,
            "api_style": cur.api_style if api_style is None else api_style,
            "language_mode": (
                cur.language_mode if language_mode is None else language_mode
            ),
            "hotwords": cur.hotwords if hotwords is None else hotwords,
        }
        self.config = CloudASRConfig.from_dict(merged)

    def load(self) -> None:
        cfg = self.config
        logger.info(
            "cloud_asr_ready",
            base_url=cfg.base_url,
            model=cfg.model,
        )

    def transcribe(self, wav_data: bytes) -> str:
        if not wav_data:
            return ""
        dur = _wav_duration_seconds(wav_data)
        if dur is not None and dur < _MIN_AUDIO_SEC:
            return ""
        cfg = self.config
        t0 = time.perf_counter()
        try:
            text, style = _transcribe_wav(wav_data, cfg)
        except urllib.error.HTTPError as exc:
            raise _http_error_to_cloud_error(exc) from exc
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        logger.info(
            "cloud_asr_transcribe_done",
            model=cfg.model,
            api_style=style,
            elapsed_ms=elapsed_ms,
            text_length=len(text),
        )
        return text


def probe_cloud_connection(cfg: CloudASRConfig) -> tuple[bool, str]:
    """Send a tiny silence WAV to verify cloud ASR endpoint connectivity."""
    if not cfg.base_url.strip() or not cfg.model.strip():
        return False, "base_url and model are required"
    try:
        text, style = _transcribe_wav(_make_probe_wav(), cfg)
    except urllib.error.HTTPError as exc:
        return False, _format_http_error(exc)
    except Exception as exc:
        return False, str(exc) or repr(exc)
    return True, text or f"{cfg.model} ({style})"
