"""Alibaba Cloud Bailian (DashScope) WebSocket streaming ASR client.

Uses the DashScope ``/api-ws/v1/inference`` duplex protocol via
``websockets.sync.client`` (lazy-imported so non-streaming paths pay zero
import overhead).

Thread-safety invariant for ``websockets.sync``:
  - Exactly one thread (``_send_thread``) connects and calls ``ws.send()``.
  - Exactly one thread (``_recv_thread``) calls ``ws.recv()``.
"""

from __future__ import annotations

import contextlib
import io
import json
import queue
import socket
import threading
import time
import urllib.parse
import uuid
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from daobidao.logger import get_logger
from daobidao.postprocess.itn import ends_with_pending_numeral
from daobidao.postprocess.replacements import ends_with_replacement_prefix

logger = get_logger(__name__)

# 100 ms at 16 kHz = 1600 samples = 3200 bytes PCM16 mono
CLOUD_STREAMING_CHUNK_SAMPLES = 1600

WS_PROTO_INFERENCE = "dashscope_ws_inference"

HOLD_TAIL_CHARS = 4
MAX_HOLDBACK_CHARS = 16

DASHSCOPE_NATIVE_SUFFIX = "/services/aigc/multimodal-generation/generation"
DASHSCOPE_WS_INFERENCE_PATH = "/api-ws/v1/inference"
_DASHSCOPE_WS_REALTIME_PATH = "/api-ws/v1/realtime"

_FINISH = object()
_ABORT = object()


def build_dashscope_ws_url(base_url: str) -> str:
    """Build the DashScope ``/api-ws/v1/inference`` WebSocket endpoint URL."""
    base = (base_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if (
        not base
        or parsed.scheme not in ("http", "https", "ws", "wss")
        or not parsed.netloc
    ):
        raise ValueError("base_url must be a valid http(s)/ws(s) URL")

    ws_scheme = "wss" if parsed.scheme in ("https", "wss") else "ws"
    path = parsed.path.rstrip("/")
    if not path.endswith(DASHSCOPE_WS_INFERENCE_PATH):
        for suffix in (
            f"/api/v1{DASHSCOPE_NATIVE_SUFFIX}",
            "/compatible-mode/v1",
            "/api/v1",
            _DASHSCOPE_WS_REALTIME_PATH,
        ):
            if path.endswith(suffix):
                path = path[: -len(suffix)]
                break
        path = f"{path}{DASHSCOPE_WS_INFERENCE_PATH}"
    return urllib.parse.urlunparse((ws_scheme, parsed.netloc, path, "", "", ""))


# ---------------------------------------------------------------------------
# Audio conversion helpers
# ---------------------------------------------------------------------------


def float32_to_pcm16_bytes(audio_chunk: np.ndarray) -> bytes:
    """Convert a float32 [-1, 1] array to little-endian 16-bit mono PCM bytes."""
    arr = np.asarray(audio_chunk, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return b""
    pcm = np.rint(np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2")
    return pcm.tobytes()


def wav_to_pcm16_bytes(wav_data: bytes) -> tuple[bytes, int]:
    """Extract little-endian 16-bit mono PCM bytes and sample rate from WAV."""
    with wave.open(io.BytesIO(wav_data), "rb") as wf:
        nchannels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if sampwidth != 2:
        raise ValueError(f"unsupported WAV sample width: {sampwidth}")
    if framerate <= 0:
        raise ValueError(f"invalid WAV sample rate: {framerate}")
    if nchannels <= 0:
        raise ValueError(f"invalid WAV channel count: {nchannels}")
    if nchannels == 1 or not frames:
        return frames, framerate
    samples = np.frombuffer(frames, dtype="<i2")
    trimmed = (samples.size // nchannels) * nchannels
    mono = (
        samples[:trimmed].reshape(-1, nchannels).astype(np.float32).mean(axis=1)
    )
    return np.rint(np.clip(mono, -32768.0, 32767.0)).astype("<i2").tobytes(), (
        framerate
    )


# ---------------------------------------------------------------------------
# Incremental delta & boundary holdback helpers
# ---------------------------------------------------------------------------


def _longest_common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


def _compute_safe_delta(emitted: str, target: str) -> str:
    """Compute an append-only suffix from ``emitted`` to ``target``.

    Prevents duplicate pastes when a server revises earlier characters.
    """
    if not target:
        return ""
    if not emitted:
        return target
    if target.startswith(emitted):
        return target[len(emitted) :]
    if len(target) <= len(emitted):
        return ""

    # Try short case-insensitive tail-anchor alignment before length slicing.
    emitted_l = emitted.lower()
    target_l = target.lower()
    max_anchor = min(6, len(emitted_l))
    for anchor_len in range(max_anchor, 1, -1):
        anchor = emitted_l[-anchor_len:]
        search_start = max(0, len(emitted_l) - anchor_len - 4)
        search_end = min(len(target_l), len(emitted_l) + anchor_len + 4)
        idx = target_l.rfind(anchor, search_start, search_end)
        if idx >= 0:
            end_pos = idx + anchor_len
            if len(emitted_l) - 2 <= end_pos <= len(emitted_l) + 4:
                return target[end_pos:]
    return target[len(emitted) :]


def _holdback_step(
    cand_delta: str,
    lookahead: str,
    replacement_keys: tuple[str, ...],
) -> int:
    if not cand_delta:
        return 0
    last = cand_delta[-1]
    if last.isascii() and last.isalnum() and lookahead:
        first = lookahead[0]
        if first.isascii() and (first.isalnum() or first in ("'", "-", ".")):
            return 1
    if ends_with_pending_numeral(cand_delta):
        for multi in ("百分之", "千分之", "零下"):
            if cand_delta.endswith(multi):
                return len(multi)
        return 1
    if replacement_keys and ends_with_replacement_prefix(
        cand_delta, replacement_keys
    ):
        return 1
    return 0


def _apply_text_holdback(
    delta: str,
    lookahead: str,
    replacement_keys: tuple[str, ...],
    max_hold: int = MAX_HOLDBACK_CHARS,
) -> tuple[str, str]:
    """Split ``delta`` into ``(emit, hold)`` without tearing words/numerals."""
    if not delta:
        return "", ""
    emit = delta
    hold = ""
    while emit:
        step = _holdback_step(emit, hold + lookahead, replacement_keys)
        if step <= 0 or len(hold) + step > max_hold:
            break
        hold = emit[-step:] + hold
        emit = emit[:-step]
    return emit, hold


class _InferenceTextTracker:
    """Tracks sentence state for ``dashscope_ws_inference``."""

    def __init__(self, replacement_keys: tuple[str, ...] = ()):
        self.replacement_keys = tuple(replacement_keys)
        self._emitted: dict[int, str] = {}
        self._prev_raw: dict[int, str] = {}
        self._latest_raw: dict[int, str] = {}
        self._pending_text: str = ""

    def handle_event(self, event: dict[str, Any]) -> tuple[str, str]:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return "", self._pending_text
        output = payload.get("output")
        if not isinstance(output, dict):
            return "", self._pending_text
        sentence = output.get("sentence")
        if not isinstance(sentence, dict):
            return "", self._pending_text
        if sentence.get("heartbeat"):
            return "", self._pending_text

        stash_obj = output.get("stash")
        stash_text = (
            str(stash_obj.get("text") or "")
            if isinstance(stash_obj, dict)
            else ""
        )
        raw_sid = sentence.get("sentence_id", 0)
        try:
            sid = int(raw_sid)
        except (TypeError, ValueError):
            sid = 0
        text = str(sentence.get("text") or "")
        sentence_end = bool(sentence.get("sentence_end", False))

        emitted = self._emitted.get(sid, "")
        if sentence_end:
            delta = _compute_safe_delta(emitted, text)
            self._emitted.pop(sid, None)
            self._prev_raw.pop(sid, None)
            self._latest_raw.pop(sid, None)
            self._pending_text = stash_text
            return delta, stash_text

        prev_raw = self._prev_raw.get(sid, "")
        self._prev_raw[sid] = text
        self._latest_raw[sid] = text

        if not prev_raw:
            self._pending_text = _compute_safe_delta(emitted, text) + stash_text
            return "", self._pending_text

        lcp_len = _longest_common_prefix_len(prev_raw, text)
        stable_end = max(0, lcp_len - HOLD_TAIL_CHARS)
        stable_prefix = text[:stable_end]
        raw_delta = _compute_safe_delta(emitted, stable_prefix)
        lookahead = text[stable_end:] + stash_text
        emit, _hold = _apply_text_holdback(
            raw_delta, lookahead, self.replacement_keys
        )
        if emit:
            self._emitted[sid] = emitted + emit
        cur_emitted = self._emitted.get(sid, "")
        self._pending_text = _compute_safe_delta(cur_emitted, text) + stash_text
        return emit, self._pending_text

    def finish_flush(self) -> str:
        parts: list[str] = []
        for sid in sorted(self._latest_raw):
            delta = _compute_safe_delta(
                self._emitted.get(sid, ""), self._latest_raw[sid]
            )
            if delta:
                parts.append(delta)
        self._emitted.clear()
        self._prev_raw.clear()
        self._latest_raw.clear()
        self._pending_text = ""
        return "".join(parts)


# ---------------------------------------------------------------------------
# Protocol payload / error helpers
# ---------------------------------------------------------------------------


def _default_connect(
    ws_url: str, *, additional_headers: dict[str, str], open_timeout: float
) -> Any:
    from websockets.sync.client import connect

    return connect(
        ws_url,
        additional_headers=additional_headers,
        open_timeout=open_timeout,
        close_timeout=2.0,
    )


def _extract_inference_error_parts(
    event: dict[str, Any],
) -> tuple[str, str, str]:
    header = event.get("header")
    if isinstance(header, dict):
        code = str(header.get("error_code") or "").strip()
        msg = str(header.get("error_message") or "").strip()
        if code and msg:
            return code, msg, f"{code}: {msg}"[:300]
        if msg:
            return code, msg, msg[:300]
        if code:
            return code, msg, code[:300]
    payload = event.get("payload")
    if isinstance(payload, dict):
        output = payload.get("output")
        if isinstance(output, dict) and output.get("error_message"):
            msg = str(output["error_message"]).strip()
            return "", msg, msg[:300]
    return "", "", json.dumps(event, ensure_ascii=False)[:300]


def _extract_inference_error(event: dict[str, Any]) -> str:
    return _extract_inference_error_parts(event)[2]


def _is_retryable_param_error(error_code: str, error_message: str) -> bool:
    code_l = (error_code or "").strip().lower()
    msg_l = (error_message or "").strip().lower()
    non_retryable = (
        "auth",
        "apikey",
        "api_key",
        "unauthorized",
        "forbidden",
        "arrearage",
        "quota",
        "throttl",
        "ratelimit",
        "rate_limit",
    )
    if any(tok in code_l for tok in non_retryable):
        return False
    if code_l in (
        "invalidparameter",
        "invalid_parameter",
        "invalid_param",
        "invalidparam",
    ):
        return True
    return any(
        tok in msg_l
        for tok in ("vocabulary", "language_hints", "unsupported param")
    )


@dataclass
class _AttemptState:
    init_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    stop_event: threading.Event = field(default_factory=threading.Event)
    init_ok: bool = False
    init_error: str | None = None
    init_error_retryable: bool = False


def _sanitize_error(message: str, api_key: str) -> str:
    text = (message or "").strip()
    if api_key and api_key in text:
        text = text.replace(api_key, "***")
    return text[:300]


# ---------------------------------------------------------------------------
# CloudStreamSession
# ---------------------------------------------------------------------------


class CloudStreamSession:
    """Manages one Bailian ``/api-ws/v1/inference`` streaming ASR utterance."""

    def __init__(
        self,
        *,
        ws_url: str,
        model: str,
        api_key: str = "",
        sample_rate: int = 16000,
        timeout_s: float = 15.0,
        language_mode: str = "mixed",
        hotwords: list[str] | tuple[str, ...] = (),
        replacement_keys: tuple[str, ...] = (),
        connect_fn: Callable[..., Any] | None = None,
    ):
        self.ws_url = ws_url
        self.model = model
        self._api_key = api_key
        self.sample_rate = int(sample_rate)
        self.timeout_s = float(timeout_s)
        self.language_mode = language_mode
        self.hotwords = tuple(h for h in hotwords if str(h).strip())
        self.replacement_keys = tuple(replacement_keys)
        self._connect_fn = connect_fn or _default_connect

        self._send_queue: queue.Queue[object] = queue.Queue()
        self._state_lock = threading.Lock()
        self._delta_buf: list[str] = []
        self._pending_text: str = ""
        self._total_samples: int = 0
        self._tracker = _InferenceTextTracker(self.replacement_keys)

        self._started = False
        self._finish_queued = False
        self._abort_event = threading.Event()
        self._finished_event = threading.Event()
        self._timed_out = False
        self._task_finished = False

        self._error: str | None = None
        self._error_logged = False
        self._task_id: str = ""

        self._send_thread: threading.Thread | None = None
        self._active_ws: Any = None
        self._active_attempt: _AttemptState | None = None
        self._ws_lock = threading.Lock()
        self._finish_deadline: float = 0.0

    @property
    def total_samples(self) -> int:
        with self._state_lock:
            return self._total_samples

    @property
    def error(self) -> str | None:
        with self._state_lock:
            return self._error

    @property
    def timed_out(self) -> bool:
        with self._state_lock:
            return self._timed_out

    @property
    def task_finished(self) -> bool:
        with self._state_lock:
            return self._task_finished

    def start(self) -> None:
        """Start the background sender thread without blocking on WS handshake."""
        if self._started:
            return
        self._started = True
        self._send_thread = threading.Thread(
            target=self._run_sender,
            name="cloud-asr-ws-send",
            daemon=True,
        )
        self._send_thread.start()

    def feed_audio(self, audio_chunk: np.ndarray) -> None:
        """Enqueue a float32 1D audio chunk for non-blocking PCM16 upload."""
        arr = np.asarray(audio_chunk, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return
        pcm = float32_to_pcm16_bytes(arr)
        self.feed_pcm_bytes(pcm, arr.size)

    def feed_pcm_bytes(self, pcm_bytes: bytes, n_samples: int) -> None:
        """Enqueue raw little-endian 16-bit mono PCM bytes."""
        if not pcm_bytes or self._abort_event.is_set():
            return
        with self._state_lock:
            self._total_samples += max(0, n_samples)
        self._send_queue.put(pcm_bytes)

    def drain(self) -> tuple[str, str]:
        """Non-blockingly drain newly committed delta and current pending text."""
        err_to_log: str | None = None
        with self._state_lock:
            delta = "".join(self._delta_buf)
            self._delta_buf.clear()
            pending = self._pending_text
            if self._error and not self._error_logged:
                self._error_logged = True
                err_to_log = self._error
        if err_to_log:
            logger.warning(
                "cloud_stream_error",
                protocol=WS_PROTO_INFERENCE,
                model=self.model,
                error=err_to_log,
            )
        return delta, pending

    def finish(self, timeout_s: float | None = None) -> tuple[str, str]:
        """Send end-of-stream signal, wait for server completion, drain text."""
        wait_timeout = (
            min(self.timeout_s, 15.0)
            if timeout_s is None
            else max(0.1, float(timeout_s))
        )
        self._finish_deadline = time.monotonic() + wait_timeout
        if not self._finish_queued and not self._abort_event.is_set():
            self._finish_queued = True
            self._send_queue.put(_FINISH)
        if not self._finished_event.wait(timeout=wait_timeout):
            with self._state_lock:
                self._timed_out = True
            logger.warning(
                "cloud_stream_finish_timeout",
                protocol=WS_PROTO_INFERENCE,
                model=self.model,
                timeout_s=wait_timeout,
            )
            self.abort()
        delta, _ = self.drain()
        return delta, ""

    def abort(self) -> None:
        """Cancel the session and release background threads and socket."""
        self._abort_event.set()
        with self._ws_lock:
            attempt = self._active_attempt
        if attempt is not None:
            attempt.stop_event.set()
            attempt.init_event.set()
            attempt.done_event.set()
        self._send_queue.put(_ABORT)
        thread = self._send_thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=0.3)
            if thread.is_alive():
                with self._ws_lock:
                    ws = self._active_ws
                if ws is not None:
                    sock = getattr(ws, "socket", None)
                    if sock is not None:
                        with contextlib.suppress(OSError):
                            sock.shutdown(socket.SHUT_RDWR)
                    with contextlib.suppress(Exception):
                        ws.close()
                thread.join(timeout=0.7)
        self._finished_event.set()

    # ------------------------------------------------------------------
    # Internal sender / receiver threads
    # ------------------------------------------------------------------

    def _set_error(self, message: str) -> None:
        sanitized = _sanitize_error(message, self._api_key)
        with self._state_lock:
            if self._error is None:
                self._error = sanitized

    def _append_text_update(self, delta: str, pending: str) -> None:
        with self._state_lock:
            if delta:
                self._delta_buf.append(delta)
            self._pending_text = pending

    def _build_headers(self) -> dict[str, str]:
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    def _build_inference_init(
        self, *, include_optional: bool
    ) -> tuple[dict[str, Any], bool]:
        self._task_id = uuid.uuid4().hex
        params: dict[str, Any] = {
            "format": "pcm",
            "sample_rate": self.sample_rate,
            "intermediate_result_enabled": True,
        }
        has_optional = False
        if include_optional:
            if self.hotwords:
                params["vocabulary"] = dict.fromkeys(self.hotwords[:50], 4)
                has_optional = True
            if self.language_mode in ("zh", "en"):
                params["language_hints"] = [self.language_mode]
                has_optional = True
        return (
            {
                "header": {
                    "action": "run-task",
                    "task_id": self._task_id,
                    "streaming": "duplex",
                },
                "payload": {
                    "task_group": "audio",
                    "task": "asr",
                    "function": "recognition",
                    "model": self.model,
                    "parameters": params,
                    "input": {},
                },
            },
            has_optional,
        )

    def _open_and_init(
        self, *, include_optional: bool, init_deadline: float
    ) -> tuple[
        Any | None,
        Any | None,
        threading.Thread | None,
        _AttemptState,
        bool,
        bool,
        str | None,
    ]:
        """Connect WS, start recv thread, send ``run-task``, await start."""
        attempt = _AttemptState()
        if self._abort_event.is_set():
            return None, None, None, attempt, False, False, None

        open_rem = init_deadline - time.monotonic()
        if open_rem <= 0.05:
            return (
                None,
                None,
                None,
                attempt,
                False,
                False,
                "timed out connecting to server",
            )

        ws_handle = self._connect_fn(
            self.ws_url,
            additional_headers=self._build_headers(),
            open_timeout=open_rem,
        )
        ws_ctx = (
            ws_handle
            if hasattr(ws_handle, "__enter__")
            and hasattr(ws_handle, "__exit__")
            else None
        )
        ws: Any = ws_handle
        recv_thread: threading.Thread | None = None
        entered = False
        try:
            if self._abort_event.is_set():
                if ws_ctx is not None:
                    with contextlib.suppress(Exception):
                        ws_ctx.__enter__()
                        ws_ctx.__exit__(None, None, None)
                else:
                    with contextlib.suppress(Exception):
                        ws_handle.close()
                return None, None, None, attempt, False, False, None

            ws = ws_ctx.__enter__() if ws_ctx is not None else ws_handle
            entered = True
            with self._ws_lock:
                self._active_ws = ws
                self._active_attempt = attempt
            if self._abort_event.is_set():
                return ws_ctx, ws, None, attempt, False, False, None

            recv_thread = threading.Thread(
                target=self._run_receiver,
                args=(ws, attempt),
                name="cloud-asr-ws-recv",
                daemon=True,
            )
            recv_thread.start()

            init_msg, has_optional = self._build_inference_init(
                include_optional=include_optional
            )
            if self._abort_event.is_set():
                return (
                    ws_ctx,
                    ws,
                    recv_thread,
                    attempt,
                    has_optional,
                    False,
                    None,
                )

            ws.send(json.dumps(init_msg, ensure_ascii=False))
            wait_rem = init_deadline - time.monotonic()
            if wait_rem <= 0.0 or not attempt.init_event.wait(timeout=wait_rem):
                return (
                    ws_ctx,
                    ws,
                    recv_thread,
                    attempt,
                    has_optional,
                    False,
                    "timed out waiting for task-started",
                )
            if not attempt.init_ok:
                return (
                    ws_ctx,
                    ws,
                    recv_thread,
                    attempt,
                    has_optional,
                    attempt.init_error_retryable,
                    attempt.init_error or "task failed before starting",
                )
            return ws_ctx, ws, recv_thread, attempt, has_optional, False, None
        except BaseException:
            self._close_attempt(
                ws_ctx if entered else None, ws, recv_thread, attempt
            )
            raise

    def _close_attempt(
        self,
        ws_ctx: Any | None,
        ws: Any | None,
        recv_thread: threading.Thread | None,
        attempt: _AttemptState | None,
    ) -> None:
        if attempt is not None:
            attempt.stop_event.set()
            attempt.init_event.set()
            attempt.done_event.set()
        if ws_ctx is not None:
            with contextlib.suppress(Exception):
                ws_ctx.__exit__(None, None, None)
        elif ws is not None:
            with contextlib.suppress(Exception):
                ws.close()
        with self._ws_lock:
            if self._active_ws is ws:
                self._active_ws = None
            if attempt is not None and self._active_attempt is attempt:
                self._active_attempt = None
        if recv_thread is not None and recv_thread.is_alive():
            recv_thread.join(timeout=1.0)

    def _run_sender(self) -> None:
        ws_ctx: Any = None
        ws: Any = None
        recv_thread: threading.Thread | None = None
        attempt: _AttemptState | None = None
        try:
            if self._abort_event.is_set():
                return

            init_budget = min(max(0.1, self.timeout_s), 10.0)
            if self._finish_deadline > 0:
                init_budget = min(
                    init_budget,
                    max(0.05, self._finish_deadline - time.monotonic()),
                )
            init_deadline = time.monotonic() + init_budget

            (
                ws_ctx,
                ws,
                recv_thread,
                attempt,
                has_optional,
                retryable,
                init_err,
            ) = self._open_and_init(
                include_optional=True, init_deadline=init_deadline
            )
            if (
                init_err
                and has_optional
                and retryable
                and not self._abort_event.is_set()
                and (init_deadline - time.monotonic()) > 0.05
            ):
                logger.debug(
                    "cloud_stream_retry_without_optional_params",
                    protocol=WS_PROTO_INFERENCE,
                    model=self.model,
                    error=_sanitize_error(init_err, self._api_key),
                )
                self._close_attempt(ws_ctx, ws, recv_thread, attempt)
                ws_ctx = None
                ws = None
                recv_thread = None
                attempt = None
                (
                    ws_ctx,
                    ws,
                    recv_thread,
                    attempt,
                    _,
                    _,
                    init_err,
                ) = self._open_and_init(
                    include_optional=False, init_deadline=init_deadline
                )

            if self._abort_event.is_set():
                return
            if init_err:
                self._set_error(init_err)
                return

            logger.debug(
                "cloud_stream_ready",
                protocol=WS_PROTO_INFERENCE,
                model=self.model,
            )

            finish_sent = False
            while (
                attempt is not None
                and not self._abort_event.is_set()
                and not attempt.done_event.is_set()
            ):
                try:
                    item = self._send_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if item is _ABORT:
                    break
                if item is _FINISH:
                    self._send_finish(ws)
                    finish_sent = True
                    break
                if isinstance(item, bytes):
                    ws.send(item)

            if (
                finish_sent
                and attempt is not None
                and not self._abort_event.is_set()
            ):
                remaining = (
                    self._finish_deadline - time.monotonic()
                    if self._finish_deadline > 0
                    else min(self.timeout_s, 15.0)
                )
                attempt.done_event.wait(timeout=max(0.05, remaining))
        except Exception as exc:
            if not self._abort_event.is_set():
                self._set_error(str(exc) or repr(exc))
        finally:
            self._close_attempt(ws_ctx, ws, recv_thread, attempt)
            self._finished_event.set()

    def _send_finish(self, ws: Any) -> None:
        ws.send(
            json.dumps(
                {
                    "header": {
                        "action": "finish-task",
                        "task_id": self._task_id,
                        "streaming": "duplex",
                    },
                    "payload": {"input": {}},
                }
            )
        )

    def _run_receiver(self, ws: Any, attempt: _AttemptState) -> None:
        try:
            while (
                not self._abort_event.is_set()
                and not attempt.stop_event.is_set()
            ):
                try:
                    raw = ws.recv(timeout=0.2)
                except TimeoutError:
                    continue
                except Exception as exc:
                    if (
                        not self._abort_event.is_set()
                        and not attempt.stop_event.is_set()
                        and not attempt.done_event.is_set()
                        # Normal server-initiated close after finish is EOF.
                        and type(exc).__name__ != "ConnectionClosedOK"
                    ):
                        err_msg = _sanitize_error(
                            str(exc) or repr(exc), self._api_key
                        )
                        if not attempt.init_ok:
                            if not attempt.init_error:
                                attempt.init_error = err_msg
                        else:
                            self._set_error(err_msg)
                    break

                if not isinstance(raw, str):
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if self._handle_inference_event(event, attempt):
                    break
        finally:
            attempt.init_event.set()
            attempt.done_event.set()

    def _handle_inference_event(
        self, event: dict[str, Any], attempt: _AttemptState
    ) -> bool:
        if attempt.stop_event.is_set() or self._abort_event.is_set():
            return True
        header = event.get("header")
        hevent = header.get("event") if isinstance(header, dict) else None
        if hevent == "task-started":
            attempt.init_ok = True
            attempt.init_event.set()
            return False
        if hevent == "task-failed":
            code, raw_msg, err_msg = _extract_inference_error_parts(event)
            if not attempt.init_ok:
                attempt.init_error = err_msg
                attempt.init_error_retryable = _is_retryable_param_error(
                    code, raw_msg
                )
                attempt.init_event.set()
            else:
                self._set_error(err_msg)
            return True
        if hevent == "result-generated":
            delta, pending = self._tracker.handle_event(event)
            self._append_text_update(delta, pending)
            return False
        if hevent == "task-finished":
            flushed = self._tracker.finish_flush()
            self._append_text_update(flushed, "")
            with self._state_lock:
                self._task_finished = True
            return True
        return False


# ---------------------------------------------------------------------------
# Streaming connectivity probe
# ---------------------------------------------------------------------------


def probe_cloud_streaming(
    *,
    ws_url: str,
    model: str,
    api_key: str = "",
    timeout_s: float = 15.0,
    language_mode: str = "mixed",
    hotwords: list[str] | tuple[str, ...] = (),
    duration_s: float = 0.4,
    sample_rate: int = 16000,
    connect_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Send a tiny silence PCM stream to verify Bailian WebSocket connectivity."""
    probe_timeout = max(0.1, min(float(timeout_s), 10.0))
    n_samples = int(sample_rate * duration_s)
    pcm = b"\x00\x00" * n_samples
    session = CloudStreamSession(
        ws_url=ws_url,
        model=model,
        api_key=api_key,
        sample_rate=sample_rate,
        timeout_s=probe_timeout,
        language_mode=language_mode,
        hotwords=hotwords,
        connect_fn=connect_fn,
    )
    try:
        session.start()
        chunk_samples = max(1, sample_rate // 10)
        chunk_bytes = chunk_samples * 2
        for offset in range(0, len(pcm), chunk_bytes):
            chunk = pcm[offset : offset + chunk_bytes]
            session.feed_pcm_bytes(chunk, len(chunk) // 2)
        text, _ = session.finish(timeout_s=probe_timeout)
        if session.error:
            return False, session.error
        if session.timed_out:
            return False, f"timed out after {probe_timeout:.1f}s"
        if not session.task_finished:
            return False, "connection closed before task-finished"
        return True, text.strip() or f"{model} ({WS_PROTO_INFERENCE})"
    except Exception as exc:
        msg = _sanitize_error(str(exc) or repr(exc), api_key)
        return False, msg
    finally:
        session.abort()
