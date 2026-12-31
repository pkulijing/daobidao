"""Alibaba Cloud Bailian (DashScope) Qwen-Audio ASR backend.

Uses a single unified protocol pair for both supported model presets
(``qwen-audio-3.1-asr-flash`` and ``qwen-audio-4-asr``):
  - Offline (non-streaming): DashScope native HTTP
    (``POST .../api/v1/services/aigc/multimodal-generation/generation``)
  - Streaming: DashScope inference WebSocket
    (``wss://.../api-ws/v1/inference`` via :mod:`daobidao.stt.cloud_stream`)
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
import wave
from dataclasses import dataclass, field
from typing import Any, ClassVar

from daobidao.logger import get_logger
from daobidao.postprocess.pipeline import normalize_hotwords_list
from daobidao.stt.base import BaseSTT, StreamEvent
from daobidao.stt.cloud_stream import (
    CLOUD_STREAMING_CHUNK_SAMPLES,
    DASHSCOPE_NATIVE_SUFFIX,
    DASHSCOPE_WS_INFERENCE_PATH,
    CloudStreamSession,
    build_dashscope_ws_url,
    probe_cloud_streaming,
)

logger = get_logger(__name__)


@dataclass(frozen=True)
class BailianModelProfile:
    """Explicit offline/streaming model pair for a Bailian Qwen-Audio preset."""

    id: str
    offline_model: str
    streaming_model: str


BAILIAN_MODEL_PROFILES: dict[str, BailianModelProfile] = {
    "qwen-audio-3.1-asr-flash": BailianModelProfile(
        id="qwen-audio-3.1-asr-flash",
        offline_model="qwen-audio-3.1-asr-flash",
        streaming_model="qwen-audio-3.1-asr-flash-streaming",
    ),
    "qwen-audio-4-asr": BailianModelProfile(
        id="qwen-audio-4-asr",
        offline_model="qwen-audio-4-asr",
        streaming_model="qwen-audio-4-asr-streaming",
    ),
}

DEFAULT_CLOUD_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_CLOUD_MODEL = "qwen-audio-3.1-asr-flash"
DEFAULT_CLOUD_TIMEOUT_S = 15.0
_VALID_LANGUAGE_MODES: tuple[str, ...] = ("mixed", "auto", "zh", "en")
_MIN_AUDIO_SEC = 0.1
_DASHSCOPE_NATIVE_PATH = f"/api/v1{DASHSCOPE_NATIVE_SUFFIX}"


def normalize_cloud_model(raw: str | None) -> str:
    """Normalize any model string to a supported Bailian preset ID."""
    if raw is None:
        return DEFAULT_CLOUD_MODEL
    ml = str(raw).strip().lower()
    if ml == "qwen-audio-4-asr" or ml.startswith("qwen-audio-4-asr-"):
        return "qwen-audio-4-asr"
    if ml == "qwen-audio-3.1-asr-flash" or ml.startswith(
        "qwen-audio-3.1-asr-flash-"
    ):
        return "qwen-audio-3.1-asr-flash"
    return DEFAULT_CLOUD_MODEL


def get_model_profile(model: str | None) -> BailianModelProfile:
    """Return the :class:`BailianModelProfile` for ``model``."""
    return BAILIAN_MODEL_PROFILES[normalize_cloud_model(model)]


def build_dashscope_native_url(base_url: str) -> str:
    """Build the DashScope native multimodal-generation HTTP endpoint URL."""
    base = (base_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if (
        not base
        or parsed.scheme not in ("http", "https", "ws", "wss")
        or not parsed.netloc
    ):
        raise ValueError("base_url must be a valid http(s)/ws(s) URL")

    http_scheme = "https" if parsed.scheme in ("https", "wss") else "http"
    path = parsed.path.rstrip("/")
    if not path.endswith(DASHSCOPE_NATIVE_SUFFIX):
        for suffix in (
            "/compatible-mode/v1",
            "/api/v1",
            DASHSCOPE_WS_INFERENCE_PATH,
            "/api-ws/v1/realtime",
        ):
            if path.endswith(suffix):
                path = path[: -len(suffix)]
                break
        path = f"{path}{_DASHSCOPE_NATIVE_PATH}"
    return urllib.parse.urlunparse(
        (http_scheme, parsed.netloc, path, "", "", "")
    )


class CloudHTTPError(RuntimeError):
    """HTTP error raised by the DashScope endpoint with formatted detail."""

    def __init__(self, status_code: int, reason: str, raw_body: bytes = b""):
        self.status_code = status_code
        self.reason = reason
        super().__init__(
            _format_http_error_parts(status_code, reason, raw_body)
        )


@dataclass
class CloudASRConfig:
    """Configuration for the Bailian Qwen-Audio ASR backend."""

    base_url: str = DEFAULT_CLOUD_BASE_URL
    api_key: str = ""
    model: str = DEFAULT_CLOUD_MODEL
    timeout_s: float = DEFAULT_CLOUD_TIMEOUT_S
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
        raw_lang = d.get("language_mode", "mixed")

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
            model=normalize_cloud_model(d.get("model")),
            timeout_s=min(120.0, max(1.0, timeout)),
            language_mode=lang,
            hotwords=normalize_hotwords_list(d.get("hotwords")),
        )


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


def _extract_choices_content(raw: dict) -> str:
    """Extract transcription text from an ``output.choices`` payload."""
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
            return _extract_choices_content(output)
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
    wav_data: bytes,
    url: str,
    cfg: CloudASRConfig,
    *,
    model_name: str,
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
            "model": model_name,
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
    """Alibaba Cloud Bailian Qwen-Audio ASR backend (native HTTP + WS)."""

    supports_streaming: ClassVar[bool] = True
    streaming_chunk_samples: ClassVar[int] = CLOUD_STREAMING_CHUNK_SAMPLES
    engine_name: ClassVar[str] = "cloud"

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_CLOUD_BASE_URL,
        api_key: str = "",
        model: str = DEFAULT_CLOUD_MODEL,
        timeout_s: float = DEFAULT_CLOUD_TIMEOUT_S,
        language_mode: str = "mixed",
        hotwords: list[str] | tuple[str, ...] | str = (),
    ):
        self.config = CloudASRConfig.from_dict(
            {
                "base_url": base_url,
                "api_key": api_key,
                "model": model,
                "timeout_s": timeout_s,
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
        language_mode: str | None = None,
        hotwords: list[str] | tuple[str, ...] | str | None = None,
    ) -> None:
        """Hot-update Bailian cloud ASR settings without recreating backend."""
        cur = self.config
        merged: dict[str, object] = {
            "base_url": cur.base_url if base_url is None else base_url,
            "api_key": cur.api_key if api_key is None else api_key,
            "model": cur.model if model is None else model,
            "timeout_s": cur.timeout_s if timeout_s is None else timeout_s,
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

    def init_stream_state(
        self,
        *,
        replacement_keys: tuple[str, ...] = (),
        sample_rate: int = 16000,
    ) -> CloudStreamSession:
        cfg = self.config
        profile = get_model_profile(cfg.model)
        ws_url = build_dashscope_ws_url(cfg.base_url)
        session = CloudStreamSession(
            ws_url=ws_url,
            model=profile.streaming_model,
            api_key=cfg.api_key,
            sample_rate=sample_rate,
            timeout_s=cfg.timeout_s,
            language_mode=cfg.language_mode,
            hotwords=cfg.hotwords,
            replacement_keys=replacement_keys,
        )
        session.start()
        return session

    def stream_step(
        self,
        audio_chunk: Any,
        state: CloudStreamSession,
        is_last: bool,
    ) -> StreamEvent:
        state.feed_audio(audio_chunk)
        if is_last:
            min_samples = int(_MIN_AUDIO_SEC * state.sample_rate)
            if state.total_samples < min_samples:
                state.abort()
                return StreamEvent(
                    committed_delta="",
                    pending_text="",
                    is_final=True,
                )
            delta, _ = state.finish(timeout_s=min(self.config.timeout_s, 15.0))
            return StreamEvent(
                committed_delta=delta,
                pending_text="",
                is_final=True,
            )
        delta, pending = state.drain()
        return StreamEvent(
            committed_delta=delta,
            pending_text=pending,
            is_final=False,
        )

    def close_stream_state(self, state: Any) -> None:
        if state is not None and hasattr(state, "abort"):
            state.abort()

    def transcribe(self, wav_data: bytes) -> str:
        if not wav_data:
            return ""
        dur = _wav_duration_seconds(wav_data)
        if dur is not None and dur < _MIN_AUDIO_SEC:
            return ""
        cfg = self.config
        profile = get_model_profile(cfg.model)
        url = build_dashscope_native_url(cfg.base_url)
        t0 = time.perf_counter()
        text = _transcribe_dashscope_native(
            wav_data, url, cfg, model_name=profile.offline_model
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        logger.info(
            "cloud_asr_transcribe_done",
            model=profile.offline_model,
            api_style="dashscope_native",
            elapsed_ms=elapsed_ms,
            text_length=len(text),
        )
        return text


def probe_cloud_connection(
    cfg: CloudASRConfig, *, streaming: bool = False
) -> tuple[bool, str]:
    """Send a tiny silence probe to verify Bailian ASR connectivity."""
    if not cfg.base_url.strip():
        return False, "base_url is required"
    profile = get_model_profile(cfg.model)
    if streaming:
        try:
            ws_url = build_dashscope_ws_url(cfg.base_url)
        except ValueError as exc:
            return False, str(exc)
        return probe_cloud_streaming(
            ws_url=ws_url,
            model=profile.streaming_model,
            api_key=cfg.api_key,
            timeout_s=cfg.timeout_s,
            language_mode=cfg.language_mode,
            hotwords=cfg.hotwords,
        )
    try:
        url = build_dashscope_native_url(cfg.base_url)
        text = _transcribe_dashscope_native(
            _make_probe_wav(), url, cfg, model_name=profile.offline_model
        )
    except urllib.error.HTTPError as exc:
        return False, _format_http_error(exc)
    except Exception as exc:
        return False, str(exc) or repr(exc)
    return True, text or f"{profile.offline_model} (dashscope_native)"
