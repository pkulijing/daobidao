"""Qwen3-ASR STT backend (offline + streaming).

离线路径:
    load(): zero-network ``local_files_only`` modelscope cache probe (fallback
            online snapshot_download with slow-download hint) →
            build Qwen3ONNXRunner (with optional CUDA/CoreML EP) +
            Qwen3Tokenizer → fast unpadded 1s warmup.

    transcribe(wav_bytes):
        1. decode wav → float32 mono 16 kHz
        2. trim leading/trailing dead silence; skip near-zero silence
        3. split utterances > 25s at low-energy boundaries (no 30s padding!)
        4. encode_audio (unpadded, 6s globally-normalized blocks) + prompt with
           optional hotwords
        5. two-stage ``language None`` gate + ``<asr_text>`` rewind (default
           ``mixed`` mode) so code-switched English is never dropped or
           translated into Chinese, and hotwords never leak on silence/noise
        6. greedy decode stopping on ``<|im_end|>``, ``<|endoftext|>``, or
           repetition loop → parse_asr_output + hotword-echo guard

流式路径(策略 E + 6s 滑动编码窗 + 35 轮长音频滑窗 + mixed 中性锚定):
详见 ``_stream.py``。
"""

from __future__ import annotations

import contextlib
import io
import logging
import threading
import time
import wave
from pathlib import Path
from typing import ClassVar, Literal

import numpy as np

from daobidao.i18n import t
from daobidao.logger import get_logger
from daobidao.postprocess.pipeline import normalize_hotwords_list
from daobidao.stt.base import BaseSTT, StreamEvent
from daobidao.stt.qwen3._feature import (
    SAMPLE_RATE,
    log_mel_spectrogram,
    split_long_audio,
    trim_silence,
)
from daobidao.stt.qwen3._onnx_runner import (
    Qwen3ONNXRunner,
    resolve_providers,
)
from daobidao.stt.qwen3._postprocess import (
    is_hotword_echo,
    is_repetition_loop,
    parse_asr_output,
)
from daobidao.stt.qwen3._prompt import (
    LANGUAGE_MODE_PREFIX,
    VALID_LANGUAGE_MODES,
    build_prompt,
    format_hotwords_prompt,
)
from daobidao.stt.qwen3._stream import (
    Qwen3StreamState,
)
from daobidao.stt.qwen3._stream import (
    init_stream_state as _init_stream_state,
)
from daobidao.stt.qwen3._stream import (
    stream_step as _stream_step,
)
from daobidao.stt.qwen3._tokenizer import Qwen3Tokenizer

logger = get_logger(__name__)

REPO_ID = "zengshuishui/Qwen3-ASR-onnx"
Variant = Literal["0.6B", "1.7B"]
VALID_VARIANTS: tuple[Variant, ...] = ("0.6B", "1.7B")

# 37 轮:snapshot_download 超过这个秒数还没返回,就在终端提一句"在下模型,
# 别急"。缓存命中时 ~1s 返回,计时器直接被 cancel。
_SLOW_DOWNLOAD_HINT_S = 3.0

_VARIANT_DOWNLOAD_SIZE: dict[str, str] = {
    "0.6B": "990 MB",
    "1.7B": "2.4 GB",
}

# Encode mel in 6s (600-frame) blocks after global log-mel normalization.
# Empirically prevents global bidirectional attention in encoder.int8.onnx
# from bleeding Chinese context over embedded English segments.
_ENCODER_WINDOW_FRAMES = 600
_MIN_ENCODER_FRAMES = 10
# Upper bound on tokens generated per segment.
_MAX_NEW_TOKENS = 400

# Minimum audio duration (0.1s). Below this we skip inference.
_MIN_SAMPLES = int(SAMPLE_RATE * 0.1)


def _required_cache_files(variant: str) -> tuple[str, ...]:
    """缓存算不算「命中」要看到的文件（相对 cache root）。"""
    return (
        f"model_{variant}/conv_frontend.onnx",
        f"model_{variant}/encoder.int8.onnx",
        f"model_{variant}/decoder.int8.onnx",
        "tokenizer/tokenizer_config.json",
        "tokenizer/vocab.json",
        "tokenizer/merges.txt",
    )


# 两代 modelscope 打「无法确认 revision」的 logger:<1.40 是自带 stderr
# handler 且 propagate=False 的 "modelscope";>=1.40 委托给 modelscope_hub。
_REVISION_WARNING_LOGGERS = ("modelscope", "modelscope_hub.download")


def _skip_revision_warning(record: logging.LogRecord) -> bool:
    return "confirm the cached file is for revision" not in record.getMessage()


@contextlib.contextmanager
def _mute_benign_revision_warning():
    """临时压掉 modelscope 那条「无法确认 revision」的 WARNING。"""
    targets = [logging.getLogger(name) for name in _REVISION_WARNING_LOGGERS]
    for target in targets:
        target.addFilter(_skip_revision_warning)
    try:
        yield
    finally:
        for target in targets:
            target.removeFilter(_skip_revision_warning)


def _resolve_none_token_id(tokenizer: Qwen3Tokenizer) -> int | None:
    """Return token ID for ``' None'`` if it encodes as a single token."""
    try:
        ids = tokenizer.encode(" None")
    except Exception:
        return None
    return ids[0] if len(ids) == 1 else None


def _build_stop_ids(tokenizer: Qwen3Tokenizer) -> set[int]:
    stops: set[int] = set()
    eos_id = getattr(tokenizer, "eos_id", None)
    if eos_id is not None:
        stops.add(eos_id)
    pad_id = getattr(tokenizer, "pad_id", None)
    if pad_id is not None:
        stops.add(pad_id)
    return stops


def _clear_cache_slice(
    caches: list[np.ndarray], start: int, length: int
) -> None:
    """Zero a short KV cache slice before rewinding ``cur_len``."""
    if not caches:
        return
    end = start + length
    for arr in caches:
        arr[:, start:end, :, :] = 0.0


class Qwen3ASRSTT(BaseSTT):
    """Qwen3-ASR int8 ONNX inference, 支持离线 + 流式(策略 E + 6s 编码窗)。"""

    supports_streaming: ClassVar[bool] = True

    def __init__(
        self,
        variant: str = "0.6B",
        *,
        language_mode: str = "mixed",
        hotwords: list[str] | tuple[str, ...] | str = (),
        device: str = "auto",
    ):
        if variant not in VALID_VARIANTS:
            raise ValueError(
                f"unknown variant {variant!r}; expected one of {VALID_VARIANTS}"
            )
        if language_mode not in VALID_LANGUAGE_MODES:
            raise ValueError(
                f"unknown language_mode {language_mode!r}; "
                f"expected one of {VALID_LANGUAGE_MODES}"
            )
        self.variant: Variant = variant  # type: ignore[assignment]
        self.language_mode: str = language_mode
        self.hotwords: list[str] = normalize_hotwords_list(hotwords)
        self.device: str = device
        self.cache_root: Path | None = None
        self._runner: Qwen3ONNXRunner | None = None
        self._tokenizer: Qwen3Tokenizer | None = None

    def configure(
        self,
        *,
        language_mode: str | None = None,
        hotwords: list[str] | tuple[str, ...] | str | None = None,
    ) -> None:
        """Hot-update decoding options without reloading ONNX sessions."""
        if language_mode is not None:
            if language_mode not in VALID_LANGUAGE_MODES:
                raise ValueError(
                    f"unknown language_mode {language_mode!r}; "
                    f"expected one of {VALID_LANGUAGE_MODES}"
                )
            self.language_mode = language_mode
        if hotwords is not None:
            self.hotwords = normalize_hotwords_list(hotwords)

    # ------------------------------------------------------------------
    # Load
    # ------------------------------------------------------------------

    def _start_slow_download_hint(self) -> threading.Timer:
        """起一个计时器,下载久了就在终端提一句。调用方负责 cancel。"""

        def _hint() -> None:
            logger.info(
                "qwen3_download_slow",
                variant=self.variant,
                message=t(
                    "stt.download_slow",
                    variant=self.variant,
                    size=_VARIANT_DOWNLOAD_SIZE.get(self.variant, ""),
                ),
            )

        timer = threading.Timer(_SLOW_DOWNLOAD_HINT_S, _hint)
        timer.daemon = True
        timer.start()
        return timer

    def load(self) -> None:
        if self._runner is not None and self._tokenizer is not None:
            return

        logger.info("qwen3_asr_loading", variant=self.variant)

        from modelscope import snapshot_download

        t0 = time.perf_counter()
        allow_patterns = [
            f"model_{self.variant}/conv_frontend.onnx",
            f"model_{self.variant}/encoder.int8.onnx",
            f"model_{self.variant}/decoder.int8.onnx",
            "tokenizer/*",
        ]

        local_root = self._probe_local_cache(allow_patterns)
        if local_root is not None:
            self.cache_root = local_root
            logger.info(
                "qwen3_cache_hit",
                variant=self.variant,
                path=str(local_root),
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )
        else:
            logger.info("qwen3_snapshot_start", variant=self.variant)
            captured = io.StringIO()
            hint = self._start_slow_download_hint()
            try:
                with contextlib.redirect_stdout(captured):
                    self.cache_root = Path(
                        snapshot_download(
                            REPO_ID, allow_patterns=allow_patterns
                        )
                    )
            except Exception:
                if captured.getvalue().strip():
                    logger.error(
                        "modelscope_stdout_at_error",
                        output=captured.getvalue(),
                    )
                raise
            finally:
                hint.cancel()
            logger.info(
                "qwen3_snapshot_done",
                variant=self.variant,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
            )

        self._log_onnx_file_sizes()

        t0 = time.perf_counter()
        providers = resolve_providers(self.device, variant=self.variant)
        logger.info("qwen3_runner_start", providers=providers)
        model_dir = self.cache_root / f"model_{self.variant}"
        if providers == ["CPUExecutionProvider"]:
            # Keep single-arg call so existing monkeypatches work unchanged.
            self._runner = Qwen3ONNXRunner(model_dir)
        else:
            self._runner = Qwen3ONNXRunner(model_dir, providers=providers)
        active_providers = getattr(self._runner, "active_providers", providers)
        logger.info(
            "qwen3_runner_ready",
            active_providers=active_providers,
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

        t0 = time.perf_counter()
        self._tokenizer = Qwen3Tokenizer(self.cache_root / "tokenizer")
        logger.info(
            "qwen3_tokenizer_ready",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

        t0 = time.perf_counter()
        logger.info("qwen3_warmup_start")
        self._warmup()
        logger.info(
            "qwen3_warmup_done",
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
        )

        logger.info("qwen3_asr_loaded", variant=self.variant)

    def _probe_local_cache(self, allow_patterns: list[str]) -> Path | None:
        """只查本地、不发网络请求地问 modelscope:缓存够不够用?"""
        from modelscope import snapshot_download

        with _mute_benign_revision_warning():
            try:
                root = Path(
                    snapshot_download(
                        REPO_ID,
                        allow_patterns=allow_patterns,
                        local_files_only=True,
                    )
                )
            except Exception as exc:
                logger.debug("qwen3_local_probe_miss", error=repr(exc))
                return None

        missing = [
            rel
            for rel in _required_cache_files(self.variant)
            if not (root / rel).exists()
        ]
        if missing:
            logger.debug(
                "qwen3_local_probe_incomplete",
                path=str(root),
                missing=missing,
            )
            return None
        return root

    def _log_onnx_file_sizes(self) -> None:
        """打 ONNX 文件 size,round 33 加的诊断,定位 cache 损坏假设。"""
        assert self.cache_root is not None
        model_dir = self.cache_root / f"model_{self.variant}"
        sizes = {}
        for name in (
            "conv_frontend.onnx",
            "encoder.int8.onnx",
            "decoder.int8.onnx",
        ):
            p = model_dir / name
            sizes[name] = p.stat().st_size if p.exists() else None
        logger.info(
            "qwen3_onnx_file_sizes",
            variant=self.variant,
            sizes=sizes,
        )

    def _warmup(self) -> None:
        """跑一遍 unpadded 1s prefill + 几步 greedy,检查输出非平凡。"""
        assert self._runner is not None
        assert self._tokenizer is not None

        rng = np.random.default_rng(0)
        audio = rng.standard_normal(SAMPLE_RATE).astype(np.float32) * 0.05
        mel = log_mel_spectrogram(audio)
        audio_features = self._runner.encode_audio(mel)

        prompt = build_prompt(audio_features.shape[1])
        prompt_ids = self._tokenizer.encode(prompt)
        input_ids = np.array([prompt_ids], dtype=np.int64)
        caches = self._runner.alloc_decoder_caches()

        logits = self._runner.decoder_step(
            input_ids, audio_features, caches, cur_len=0
        )

        prefill_stats = _logits_stats(logits)
        logger.info(
            "qwen3_warmup_logits_stats",
            variant=self.variant,
            **prefill_stats,
        )

        if not prefill_stats["all_finite"]:
            raise RuntimeError(
                f"qwen3 warmup produced degenerate output (variant="
                f"{self.variant}): logits 非 finite,stats={prefill_stats}"
            )
        if not prefill_stats["any_nonzero"]:
            raise RuntimeError(
                f"qwen3 warmup produced degenerate output (variant="
                f"{self.variant}): logits 全 0,stats={prefill_stats}"
            )

        eos_id = self._tokenizer.eos_id
        cur_len = len(prompt_ids)
        generated: list[int] = []
        for _ in range(5):
            next_id = int(np.argmax(logits[0, -1]))
            if next_id == eos_id:
                break
            generated.append(next_id)
            next_input = np.array([[next_id]], dtype=np.int64)
            logits = self._runner.decoder_step(
                next_input, audio_features, caches, cur_len
            )
            cur_len += 1

        logger.info(
            "qwen3_warmup_greedy",
            variant=self.variant,
            generated_count=len(generated),
            generated_ids=generated[:5],
        )

        if not generated:
            raise RuntimeError(
                f"qwen3 warmup produced degenerate output (variant="
                f"{self.variant}): greedy decode 第 1 步就选 EOS,"
                f"prefill_stats={prefill_stats}"
            )

    # ------------------------------------------------------------------
    # Transcribe (offline)
    # ------------------------------------------------------------------

    def transcribe(self, wav_data: bytes) -> str:
        if not wav_data:
            return ""
        self.load()
        assert self._runner is not None and self._tokenizer is not None

        audio = _wav_bytes_to_float32(wav_data)
        if len(audio) < _MIN_SAMPLES:
            return ""

        trimmed = trim_silence(audio)
        if len(trimmed) < _MIN_SAMPLES:
            return ""

        segments = split_long_audio(trimmed, max_sec=25.0)
        parts: list[str] = []
        for seg in segments:
            if len(seg) < _MIN_SAMPLES:
                continue
            seg_text = self._transcribe_segment(seg)
            if seg_text:
                parts.append(seg_text)

        return _join_segments(parts)

    def _transcribe_segment(self, audio: np.ndarray) -> str:
        assert self._runner is not None and self._tokenizer is not None
        runner = self._runner
        tok = self._tokenizer

        mel = log_mel_spectrogram(audio)
        audio_features = _encode_windowed_mel(runner, mel)

        hotwords = list(self.hotwords)
        mode = self.language_mode
        system_prompt = format_hotwords_prompt(hotwords)
        prompt = build_prompt(
            audio_features.shape[1], system_prompt=system_prompt
        )
        prompt_ids = tok.encode(prompt)
        input_ids = np.array([prompt_ids], dtype=np.int64)

        caches = runner.alloc_decoder_caches()
        logits = runner.decoder_step(
            input_ids, audio_features, caches, cur_len=0
        )
        base_len = len(prompt_ids)
        cur_len = base_len

        logger.info(
            "qwen3_transcribe_prefill_done",
            variant=self.variant,
            language_mode=mode,
            prompt_len=base_len,
            audio_features_shape=list(audio_features.shape),
            **_logits_stats(logits),
        )

        stop_ids = _build_stop_ids(tok)
        none_id = _resolve_none_token_id(tok)
        asr_text_id = getattr(tok, "asr_text_id", None)

        if mode in ("mixed", "zh", "en") and asr_text_id is not None:
            # Stage 1: probe 2 tokens to detect non-speech ("language None").
            t0 = int(np.argmax(logits[0, -1]))
            if t0 in stop_ids:
                logger.info("qwen3_transcribe_non_speech", stage="probe_eos")
                return ""
            l1 = runner.decoder_step(
                np.array([[t0]], dtype=np.int64),
                audio_features,
                caches,
                base_len,
            )
            t1 = int(np.argmax(l1[0, -1]))
            if none_id is not None and t1 == none_id:
                logger.info(
                    "qwen3_transcribe_non_speech",
                    stage="language_none",
                    probe_ids=[t0, t1],
                )
                return ""

            # Stage 2: rewind KV cursor and step target anchor tokens.
            _clear_cache_slice(caches, base_len, 2)
            anchor_ids = (
                [asr_text_id]
                if mode == "mixed"
                else tok.encode(LANGUAGE_MODE_PREFIX[mode])
            )
            cur_len = base_len
            for aid in anchor_ids:
                logits = runner.decoder_step(
                    np.array([[aid]], dtype=np.int64),
                    audio_features,
                    caches,
                    cur_len,
                )
                cur_len += 1

        generated: list[int] = []
        hit_stop = False
        hit_repeat = False
        for _ in range(_MAX_NEW_TOKENS):
            next_id = int(np.argmax(logits[0, -1]))
            if next_id in stop_ids:
                hit_stop = True
                break
            generated.append(next_id)
            if is_repetition_loop(generated):
                hit_repeat = True
                break
            if cur_len + 1 > runner.max_total_len:
                break
            next_input = np.array([[next_id]], dtype=np.int64)
            logits = runner.decoder_step(
                next_input, audio_features, caches, cur_len
            )
            cur_len += 1

        logger.info(
            "qwen3_transcribe_decode_done",
            variant=self.variant,
            generated_count=len(generated),
            first_5_token_ids=generated[:5],
            hit_eos=hit_stop,
            hit_repeat=hit_repeat,
            hit_max=(
                not hit_stop
                and not hit_repeat
                and len(generated) == _MAX_NEW_TOKENS
            ),
        )

        raw = tok.decode(generated, skip_special_tokens=True)
        text = parse_asr_output(raw)
        if hotwords and is_hotword_echo(text, hotwords):
            logger.warning("qwen3_hotword_echo_dropped", text=text)
            return ""
        return text

    # ------------------------------------------------------------------
    # Streaming(策略 E + 6s 滑动编码窗,详见 _stream.py)
    # ------------------------------------------------------------------

    def init_stream_state(
        self, *, replacement_keys: tuple[str, ...] = ()
    ) -> Qwen3StreamState:
        """为一次按键→说话→松手周期初始化状态。"""
        self.load()
        assert self._runner is not None and self._tokenizer is not None
        hotwords = tuple(self.hotwords)
        mode = self.language_mode
        return _init_stream_state(
            self._runner,
            self._tokenizer,
            system_prompt=format_hotwords_prompt(hotwords),
            language_mode=mode,
            replacement_keys=replacement_keys,
            hotwords=hotwords,
        )

    def stream_step(
        self,
        audio_chunk: np.ndarray,
        state: Qwen3StreamState,
        is_last: bool,
    ) -> StreamEvent:
        """增量喂一段音频 chunk;具体算法见 ``_stream.py``。"""
        assert self._runner is not None and self._tokenizer is not None
        return _stream_step(
            state,
            audio_chunk,
            is_last,
            runner=self._runner,
            tokenizer=self._tokenizer,
        )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _encode_windowed_mel(
    runner: Qwen3ONNXRunner, mel: np.ndarray
) -> np.ndarray:
    """Encode a globally-normalized log-mel spectrogram in <= 6s blocks."""
    n_frames = mel.shape[1]
    if n_frames <= _ENCODER_WINDOW_FRAMES:
        return runner.encode_audio(mel)
    pieces: list[np.ndarray] = []
    for start in range(0, n_frames, _ENCODER_WINDOW_FRAMES):
        block = mel[:, start : start + _ENCODER_WINDOW_FRAMES]
        if block.shape[1] < _MIN_ENCODER_FRAMES:
            continue
        pieces.append(runner.encode_audio(block))
    if not pieces:
        return runner.encode_audio(mel)
    if len(pieces) == 1:
        return pieces[0]
    return np.concatenate(pieces, axis=1)


def _join_segments(parts: list[str]) -> str:
    if not parts:
        return ""
    out = parts[0]
    for seg in parts[1:]:
        if (
            out
            and seg
            and out[-1].isascii()
            and out[-1].isalnum()
            and seg[0].isascii()
            and seg[0].isalnum()
        ):
            out += " " + seg
        else:
            out += seg
    return out


def _logits_stats(logits: np.ndarray) -> dict:
    """Logits 统计,塞进 structlog event。"""
    finite = np.isfinite(logits)
    return {
        "all_finite": bool(finite.all()),
        "any_nonzero": bool((logits != 0).any()),
        "shape": list(logits.shape),
        "min": float(logits[finite].min()) if finite.any() else None,
        "max": float(logits[finite].max()) if finite.any() else None,
        "mean": float(logits[finite].mean()) if finite.any() else None,
    }


def _wav_bytes_to_float32(wav_data: bytes) -> np.ndarray:
    """Decode a 16 kHz 16-bit mono WAV blob to float32 [-1, 1] 1D array."""
    buf = io.BytesIO(wav_data)
    with wave.open(buf, "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
