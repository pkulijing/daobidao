"""Qwen3-ASR 流式识别状态机 —— 策略 E + 6s 滑动编码窗 + 长音频滑窗 + 混合语种中性锚定。

升级要点:
  1. **6s 滑动编码窗** (``ENCODER_WINDOW_SEC = 6.0``):
     不再对孤立的 2s slice 单独归一化编码(此前 2s 边界 cosine sim 跌至 0.16,
     跨边界英文词会被撕裂)。窗口内音频累积到 6s 才冻结进 ``frozen_af_pieces``，
     同时维护全局 ``running_log_mel_max``，防止静音段被局部归一化放大成幻觉，
     也防止 encoder.int8.onnx 跨长距离全局 attention 抹掉嵌入英文段。
  2. **长音频滑窗 (35 轮)**:
     ``audio_features`` 超过 ``MAX_AUDIO_TOKENS = 700`` 时折叠截尾；
     ``committed_tokens`` 超过 ``MAX_COMMITTED_TOKENS = 400`` 时仅对 prefill
     slice 截尾（``state.committed_tokens`` 本体保持完整）。
  3. **两阶段 ``language None`` 门控 + ``<asr_text>`` 中性锚定**:
     在 ``mixed`` 模式下，首段检测到语音时先探测 2 token 排除 ``language None``
     (静音 / 噪声 0% 热词泄漏)，再 rewind KV 游标直接喂 ``<asr_text>``，避免
     chunk 0 锁定 ``language Chinese`` 后丢弃或翻译后续英文。
  4. **``ROLLBACK_TOKENS = 3`` + 智能边界 holdback**:
     默认保留 3 个未定稿 token（避免中英混合边界的英文片段被整体回退丢弃，
     同时提升首字响应），并在 commit 边界动态扩展 holdback 至最多 16 token，
     避开未完结的英文词、中文数字前缀和自定义替换词前缀。
  5. **``<|endoftext|>`` 停机 + 重复循环检测**。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from daobidao.logger import get_logger
from daobidao.postprocess.itn import ends_with_pending_numeral
from daobidao.postprocess.replacements import ends_with_replacement_prefix
from daobidao.stt.base import (
    STREAMING_CHUNK_SAMPLES,
    STREAMING_CHUNK_SEC,
    StreamEvent,
    StreamingKVOverflowError,
)
from daobidao.stt.qwen3._feature import (
    N_FFT,
    SAMPLE_RATE,
    compute_raw_log_mel,
    normalize_log_mel,
)
from daobidao.stt.qwen3._onnx_runner import Qwen3ONNXRunner
from daobidao.stt.qwen3._postprocess import (
    is_hotword_echo,
    is_repetition_loop,
    parse_asr_output,
)
from daobidao.stt.qwen3._prompt import (
    AUDIO_END,
    AUDIO_START,
    IM_END,
    IM_START,
    LANGUAGE_MODE_PREFIX,
)
from daobidao.stt.qwen3._tokenizer import Qwen3Tokenizer

logger = get_logger(__name__)

# --------------------------------------------------------------------------
# Streaming knobs
# --------------------------------------------------------------------------

CHUNK_SIZE_SEC = STREAMING_CHUNK_SEC
CHUNK_SIZE_SAMPLES = STREAMING_CHUNK_SAMPLES

# 6s 滚动编码窗: 防止 encoder.int8.onnx 跨长距离全局 attention 抹掉中英混合中的英文段
ENCODER_WINDOW_SEC = 6.0
ENCODER_WINDOW_SAMPLES = int(ENCODER_WINDOW_SEC * SAMPLE_RATE)

# 保留 3 个未定稿 token: 防止中英混合时整段英文被回退丢弃，同时边界由 holdback 保护
ROLLBACK_TOKENS = 3

# 智能边界 holdback 上限，防止 pending 无限期不吐字
MAX_HOLDBACK_TOKENS = 16

MAX_NEW_TOKENS_PER_CHUNK = 32

# 长音频滑窗 (35 轮): audio_features 超此值时折叠 pieces 并截尾保留最后 N 个
MAX_AUDIO_TOKENS = 700
# 长音频滑窗 (35 轮): committed_tokens 超此值时仅截 prefill slice(state 本体不动)
MAX_COMMITTED_TOKENS = 400

# log_mel_spectrogram 最小可接受长度: reflect pad 需要 audio >= N_FFT // 2
_MIN_CHUNK_SAMPLES_FOR_MEL = N_FFT // 2 + 1


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


@dataclass
class Qwen3StreamState:
    """一次"按键→说话→松手"周期的私有状态。由 :func:`init_stream_state` 创建。"""

    # --- prompt 结构 ---
    chat_prefix_ids: list[int]
    chat_suffix_ids: list[int]
    audio_pad_id: int
    eos_id: int

    # --- decoder KV cache ---
    caches: list[np.ndarray]

    # --- 解码策略与防泄漏 ---
    language_mode: str = "mixed"
    system_prompt: str = ""
    hotwords: tuple[str, ...] = ()
    none_id: int | None = None
    pad_id: int | None = None
    asr_text_id: int | None = None
    replacement_keys: tuple[str, ...] = ()
    speech_started: bool = False

    # --- 音频累积(6s 滑动编码窗) ---
    frozen_af_pieces: list[np.ndarray] = field(default_factory=list)
    window_audio: np.ndarray = field(
        default_factory=lambda: np.zeros(0, dtype=np.float32)
    )
    running_log_mel_max: float | None = None

    pending_audio: np.ndarray = field(
        default_factory=lambda: np.zeros(0, dtype=np.float32)
    )
    total_audio_samples: int = 0

    # --- 文本状态 ---
    committed_tokens: list[int] = field(default_factory=list)
    pending_tokens: list[int] = field(default_factory=list)
    committed_text: str = ""
    chunk_count: int = 0

    @property
    def audio_features_pieces(self) -> list[np.ndarray]:
        """向后兼容别名: 返回已冻结的 encoder feature 片段列表。"""
        return self.frozen_af_pieces


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def _resolve_none_id(tokenizer: Qwen3Tokenizer) -> int | None:
    try:
        ids = tokenizer.encode(" None")
    except Exception:
        return None
    return ids[0] if len(ids) == 1 else None


def _clear_cache_slice(
    caches: list[np.ndarray], start: int, length: int
) -> None:
    if not caches:
        return
    end = start + length
    for arr in caches:
        arr[:, start:end, :, :] = 0.0


def init_stream_state(
    runner: Qwen3ONNXRunner,
    tokenizer: Qwen3Tokenizer,
    *,
    system_prompt: str = "",
    language_mode: str = "mixed",
    replacement_keys: tuple[str, ...] = (),
    hotwords: tuple[str, ...] = (),
) -> Qwen3StreamState:
    """初始化一次流式周期: prefill chat prefix (含可选热词) 到 KV cache。"""
    chat_prefix = (
        f"{IM_START}system\n{system_prompt}{IM_END}\n"
        f"{IM_START}user\n{AUDIO_START}"
    )
    chat_suffix = f"{AUDIO_END}{IM_END}\n{IM_START}assistant\n"

    chat_prefix_ids = tokenizer.encode(chat_prefix)
    chat_suffix_ids = tokenizer.encode(chat_suffix)

    audio_pad_id = tokenizer.audio_pad_id
    eos_id = tokenizer.eos_id
    if audio_pad_id is None or eos_id is None:
        raise RuntimeError("tokenizer 缺 audio_pad_id / eos_id,无法启动流式")

    caches = runner.alloc_decoder_caches()
    dummy_af = np.zeros((1, 1, runner.audio_feature_dim), dtype=np.float32)
    runner.decoder_step(
        np.array([chat_prefix_ids], dtype=np.int64),
        dummy_af,
        caches,
        0,
    )

    return Qwen3StreamState(
        chat_prefix_ids=chat_prefix_ids,
        chat_suffix_ids=chat_suffix_ids,
        audio_pad_id=audio_pad_id,
        eos_id=eos_id,
        caches=caches,
        language_mode=language_mode,
        system_prompt=system_prompt,
        hotwords=tuple(hotwords),
        none_id=_resolve_none_id(tokenizer),
        pad_id=getattr(tokenizer, "pad_id", None),
        asr_text_id=getattr(tokenizer, "asr_text_id", None),
        replacement_keys=tuple(replacement_keys),
    )


def _encode_windowed(
    state: Qwen3StreamState,
    encode_slice: np.ndarray,
    runner: Qwen3ONNXRunner,
) -> np.ndarray | None:
    """将新音频追加进 6s 滚动编码窗，冻结满窗块并强制 MAX_AUDIO_TOKENS 滑窗。"""
    if encode_slice.size > 0:
        state.window_audio = np.concatenate([state.window_audio, encode_slice])

    while state.window_audio.size >= ENCODER_WINDOW_SAMPLES:
        block = state.window_audio[:ENCODER_WINDOW_SAMPLES]
        state.window_audio = state.window_audio[ENCODER_WINDOW_SAMPLES:]
        raw_mel = compute_raw_log_mel(block)
        block_max = float(raw_mel.max())
        if (
            state.running_log_mel_max is None
            or block_max > state.running_log_mel_max
        ):
            state.running_log_mel_max = block_max
        mel = normalize_log_mel(raw_mel, max_val=state.running_log_mel_max)
        state.frozen_af_pieces.append(runner.encode_audio(mel))

    # 滑窗折叠: 避免 frozen_af_pieces 无限增长。
    if state.frozen_af_pieces:
        total_frozen = sum(p.shape[1] for p in state.frozen_af_pieces)
        if total_frozen > MAX_AUDIO_TOKENS or (
            total_frozen == MAX_AUDIO_TOKENS and len(state.frozen_af_pieces) > 1
        ):
            folded = np.concatenate(state.frozen_af_pieces, axis=1)
            state.frozen_af_pieces = [folded[:, -MAX_AUDIO_TOKENS:, :]]

    tail_af: np.ndarray | None = None
    if state.window_audio.size >= _MIN_CHUNK_SAMPLES_FOR_MEL:
        raw_tail = compute_raw_log_mel(state.window_audio)
        tail_max = float(raw_tail.max())
        if (
            state.running_log_mel_max is None
            or tail_max > state.running_log_mel_max
        ):
            state.running_log_mel_max = tail_max
        mel_tail = normalize_log_mel(
            raw_tail, max_val=state.running_log_mel_max
        )
        tail_af = runner.encode_audio(mel_tail)

    pieces: list[np.ndarray] = list(state.frozen_af_pieces)
    if tail_af is not None:
        pieces.append(tail_af)

    if not pieces:
        return None
    audio_features = (
        pieces[0] if len(pieces) == 1 else np.concatenate(pieces, axis=1)
    )
    if audio_features.shape[1] > MAX_AUDIO_TOKENS:
        audio_features = audio_features[:, -MAX_AUDIO_TOKENS:, :]
        if tail_af is None:
            state.frozen_af_pieces = [audio_features]
        else:
            keep_frozen = max(0, MAX_AUDIO_TOKENS - tail_af.shape[1])
            if keep_frozen == 0:
                state.frozen_af_pieces = []
            else:
                frozen = np.concatenate(state.frozen_af_pieces, axis=1)
                state.frozen_af_pieces = [frozen[:, -keep_frozen:, :]]
    return audio_features


def _should_hold_boundary(
    cand_delta: str,
    pending_tail: str,
    replacement_keys: tuple[str, ...],
) -> bool:
    """判断是否应再回退 1 个 token，以免撕裂英文词/中文数字/替换词。"""
    if not cand_delta:
        return False
    last = cand_delta[-1]
    if last.isascii() and last.isalnum():
        if not pending_tail:
            return False
        first = pending_tail[0]
        if first.isascii() and (first.isalnum() or first in ("'", "-", ".")):
            return True
    if ends_with_pending_numeral(cand_delta):
        return True
    return bool(
        replacement_keys
        and ends_with_replacement_prefix(cand_delta, replacement_keys)
    )


def _apply_boundary_holdback(
    state: Qwen3StreamState,
    new_generated: list[int],
    commit_count: int,
    *,
    min_commit: int,
    tokenizer: Qwen3Tokenizer,
) -> int:
    """回退 commit_count 以避开英文词/中文数字/替换词边界。"""
    while (
        commit_count > min_commit
        and (len(new_generated) - commit_count) < MAX_HOLDBACK_TOKENS
    ):
        cand_raw = tokenizer.decode(
            state.committed_tokens + new_generated[:commit_count],
            skip_special_tokens=True,
        )
        cand_text = parse_asr_output(cand_raw)
        cand_delta = cand_text[len(state.committed_text) :]
        pending_tail = tokenizer.decode(
            new_generated[commit_count:], skip_special_tokens=True
        )
        if _should_hold_boundary(
            cand_delta, pending_tail, state.replacement_keys
        ):
            commit_count -= 1
        else:
            break
    return commit_count


def stream_step(
    state: Qwen3StreamState,
    audio_chunk: np.ndarray,
    is_last: bool,
    *,
    runner: Qwen3ONNXRunner,
    tokenizer: Qwen3Tokenizer,
) -> StreamEvent:
    """增量喂一段音频,返回本步 committed 增量。"""
    if audio_chunk.ndim != 1:
        raise ValueError(
            f"stream_step expects 1D audio chunk, got shape {audio_chunk.shape}"
        )
    if audio_chunk.dtype != np.float32:
        audio_chunk = audio_chunk.astype(np.float32)

    if audio_chunk.size > 0:
        state.pending_audio = np.concatenate([state.pending_audio, audio_chunk])
        state.total_audio_samples += audio_chunk.size

    if not is_last and state.pending_audio.size < CHUNK_SIZE_SAMPLES:
        return StreamEvent(
            committed_delta="",
            pending_text="",
            is_final=False,
        )

    if (
        is_last
        and state.pending_audio.size < _MIN_CHUNK_SAMPLES_FOR_MEL
        and not state.window_audio.size
    ):
        return _finalize_empty(state, tokenizer)

    encode_slice = state.pending_audio
    state.pending_audio = np.zeros(0, dtype=np.float32)

    logger.debug(
        "stream_step_begin",
        chunk_idx=state.chunk_count,
        is_last=is_last,
        encode_slice_samples=int(encode_slice.size),
        window_audio_samples=int(state.window_audio.size),
        committed_token_count=len(state.committed_tokens),
        pending_token_count=len(state.pending_tokens),
    )

    audio_features = _encode_windowed(state, encode_slice, runner)
    if audio_features is None:
        return _finalize_empty(state, tokenizer)
    if is_last:
        # 末段收尾: 将尾部窗口结果一并封入 frozen_af_pieces, 保证滑窗后单片且完整
        state.frozen_af_pieces = [audio_features]
        state.window_audio = np.zeros(0, dtype=np.float32)
    # 动态 KV 预算 (避免热词 chat_prefix_ids 或两阶段 anchor_prefix 挤爆 max_total_len)
    anchor_reserve = (
        4
        if not state.speech_started
        and not state.committed_tokens
        and state.language_mode in ("zh", "en")
        else 0
    )
    avail_kv = max(
        0,
        runner.max_total_len
        - len(state.chat_prefix_ids)
        - len(state.chat_suffix_ids)
        - MAX_NEW_TOKENS_PER_CHUNK
        - anchor_reserve,
    )
    audio_cap = min(MAX_AUDIO_TOKENS, avail_kv)
    committed_cap = min(MAX_COMMITTED_TOKENS, max(0, avail_kv - audio_cap))
    if avail_kv < MAX_AUDIO_TOKENS + MAX_COMMITTED_TOKENS:
        committed_cap = min(
            MAX_COMMITTED_TOKENS,
            max(min(256, avail_kv // 3), avail_kv - audio_cap),
        )
        audio_cap = min(MAX_AUDIO_TOKENS, max(0, avail_kv - committed_cap))

    if audio_features.shape[1] > audio_cap:
        audio_features = audio_features[:, -audio_cap:, :]
        state.frozen_af_pieces = [audio_features]
    n_af = audio_features.shape[1]

    # committed 端滑窗 (35 轮): 只截 prefill slice,不动 state.committed_tokens 本体
    if len(state.committed_tokens) > committed_cap:
        committed_for_prefill = (
            state.committed_tokens[-committed_cap:] if committed_cap > 0 else []
        )
    else:
        committed_for_prefill = state.committed_tokens

    mid_ids = (
        [state.audio_pad_id] * n_af
        + state.chat_suffix_ids
        + committed_for_prefill
    )

    prefill_start = len(state.chat_prefix_ids)
    prefill_end = prefill_start + len(mid_ids)
    need = prefill_end + MAX_NEW_TOKENS_PER_CHUNK
    if need > runner.max_total_len:
        raise StreamingKVOverflowError(
            f"decoder KV cache 不够:需要 {need} > "
            f"max_total_len={runner.max_total_len}"
            f"(audio_features={n_af}, committed={len(state.committed_tokens)})"
        )

    prefill_logits = runner.decoder_step(
        np.array([mid_ids], dtype=np.int64),
        audio_features,
        state.caches,
        prefill_start,
    )

    stop_ids: set[int] = {state.eos_id}
    if state.pad_id is not None:
        stop_ids.add(state.pad_id)

    asr_text_id = state.asr_text_id
    use_two_stage_gate = (
        not state.speech_started
        and not state.committed_tokens
        and state.language_mode in ("mixed", "zh", "en")
        and asr_text_id is not None
        and state.none_id is not None
    )

    anchor_prefix: list[int] = []
    decode_logits = prefill_logits
    decode_cur_len = prefill_end

    if use_two_stage_gate:
        t0 = int(np.argmax(prefill_logits[0, -1]))
        if t0 in stop_ids:
            state.chunk_count += 1
            return StreamEvent(
                committed_delta="",
                pending_text="",
                is_final=is_last,
            )
        l1 = runner.decoder_step(
            np.array([[t0]], dtype=np.int64),
            audio_features,
            state.caches,
            prefill_end,
        )
        t1 = int(np.argmax(l1[0, -1]))
        if t1 == state.none_id:
            logger.debug(
                "stream_step_non_speech",
                chunk_idx=state.chunk_count,
                is_last=is_last,
                probe_ids=[t0, t1],
            )
            state.chunk_count += 1
            return StreamEvent(
                committed_delta="",
                pending_text="",
                is_final=is_last,
            )

        state.speech_started = True
        _clear_cache_slice(state.caches, prefill_end, 2)
        if state.language_mode == "mixed":
            assert asr_text_id is not None
            anchor_prefix = [asr_text_id]
        else:
            anchor_prefix = tokenizer.encode(
                LANGUAGE_MODE_PREFIX[state.language_mode]
            )
        for aid in anchor_prefix:
            decode_logits = runner.decoder_step(
                np.array([[aid]], dtype=np.int64),
                audio_features,
                state.caches,
                decode_cur_len,
            )
            decode_cur_len += 1

    decoded_tail, _ = _greedy_decode(
        runner=runner,
        first_logits=decode_logits,
        audio_features=audio_features,
        caches=state.caches,
        stop_ids=stop_ids,
        cur_len=decode_cur_len,
        max_new=MAX_NEW_TOKENS_PER_CHUNK,
    )
    new_generated = anchor_prefix + decoded_tail

    raw_decoded = tokenizer.decode(new_generated, skip_special_tokens=True)
    logger.debug(
        "stream_step_generated",
        chunk_idx=state.chunk_count,
        is_last=is_last,
        n_new_tokens=len(new_generated),
        max_new=MAX_NEW_TOKENS_PER_CHUNK,
        new_token_ids=new_generated,
        raw_decoded=raw_decoded,
    )

    # --- marker-anchored split + smart boundary holdback ---
    prev_committed_len = len(state.committed_tokens)
    committed_has_marker = (
        asr_text_id is not None and asr_text_id in state.committed_tokens
    )

    if is_last:
        state.committed_tokens.extend(new_generated)
        state.pending_tokens = []
        split_mode = "is_last"
    elif committed_has_marker:
        commit_count = max(0, len(new_generated) - ROLLBACK_TOKENS)
        if commit_count > 0:
            commit_count = _apply_boundary_holdback(
                state,
                new_generated,
                commit_count,
                min_commit=0,
                tokenizer=tokenizer,
            )
        if commit_count > 0:
            state.committed_tokens.extend(new_generated[:commit_count])
            state.pending_tokens = new_generated[commit_count:]
            split_mode = "normal"
        else:
            state.pending_tokens = new_generated
            split_mode = "normal_short"
    else:
        marker_idx_in_new = -1
        if asr_text_id is not None:
            try:
                marker_idx_in_new = new_generated.index(asr_text_id)
            except ValueError:
                marker_idx_in_new = -1

        if marker_idx_in_new < 0:
            state.pending_tokens = new_generated
            split_mode = "deferred_no_marker"
        else:
            post_marker = new_generated[marker_idx_in_new + 1 :]
            tail_pending_n = min(len(post_marker), ROLLBACK_TOKENS)
            commit_up_to = len(new_generated) - tail_pending_n
            commit_up_to = _apply_boundary_holdback(
                state,
                new_generated,
                commit_up_to,
                min_commit=marker_idx_in_new + 1,
                tokenizer=tokenizer,
            )
            state.committed_tokens.extend(new_generated[:commit_up_to])
            state.pending_tokens = new_generated[commit_up_to:]
            split_mode = "first_marker"

    state.chunk_count += 1

    # --- 计算 committed_delta ---
    committed_raw = tokenizer.decode(
        state.committed_tokens, skip_special_tokens=True
    )
    if asr_text_id is not None and asr_text_id not in state.committed_tokens:
        new_committed_text = ""
    else:
        new_committed_text = parse_asr_output(committed_raw)

    if state.hotwords and is_hotword_echo(new_committed_text, state.hotwords):
        logger.warning(
            "stream_hotword_echo_dropped",
            text=new_committed_text,
        )
        del state.committed_tokens[prev_committed_len:]
        state.pending_tokens = []
        if not state.committed_tokens:
            state.speech_started = False
        new_committed_text = state.committed_text

    committed_delta = new_committed_text[len(state.committed_text) :]
    state.committed_text = new_committed_text

    pending_raw = tokenizer.decode(
        state.pending_tokens, skip_special_tokens=True
    )
    pending_text = parse_asr_output(pending_raw)

    logger.debug(
        "stream_step_split",
        chunk_idx=state.chunk_count - 1,
        is_last=is_last,
        split_mode=split_mode,
        committed_total=len(state.committed_tokens),
        pending_total=len(state.pending_tokens),
        committed_raw=committed_raw,
        committed_text=new_committed_text,
        committed_delta=committed_delta,
        pending_raw=pending_raw,
        pending_text=pending_text,
    )

    return StreamEvent(
        committed_delta=committed_delta,
        pending_text=pending_text,
        is_final=is_last,
    )


# --------------------------------------------------------------------------
# Internal helpers
# --------------------------------------------------------------------------


def _greedy_decode(
    *,
    runner: Qwen3ONNXRunner,
    first_logits: np.ndarray,
    audio_features: np.ndarray,
    caches: list[np.ndarray],
    stop_ids: set[int],
    cur_len: int,
    max_new: int,
) -> tuple[list[int], int]:
    """贪心自回归: 从 first_logits 起循环喂 argmax，直到 stop token / 重复 / 上限。"""
    generated: list[int] = []
    logits = first_logits
    for _ in range(max_new):
        nid = int(np.argmax(logits[0, -1]))
        if nid in stop_ids:
            break
        generated.append(nid)
        if is_repetition_loop(generated):
            break
        if cur_len + 1 > runner.max_total_len:
            raise StreamingKVOverflowError(
                f"KV cache overflow during generation at cur_len={cur_len}"
            )
        logits = runner.decoder_step(
            np.array([[nid]], dtype=np.int64),
            audio_features,
            caches,
            cur_len,
        )
        cur_len += 1
    return generated, cur_len


def _finalize_empty(
    state: Qwen3StreamState, tokenizer: Qwen3Tokenizer
) -> StreamEvent:
    """is_last=True 但没有可处理音频: 把 pending 并入 committed 即可。"""
    if state.pending_tokens:
        prev_committed_len = len(state.committed_tokens)
        state.committed_tokens.extend(state.pending_tokens)
        state.pending_tokens = []
        new_committed_text = parse_asr_output(
            tokenizer.decode(state.committed_tokens, skip_special_tokens=True)
        )
        if state.hotwords and is_hotword_echo(
            new_committed_text, state.hotwords
        ):
            del state.committed_tokens[prev_committed_len:]
            new_committed_text = state.committed_text
        committed_delta = new_committed_text[len(state.committed_text) :]
        state.committed_text = new_committed_text
    else:
        committed_delta = ""
    return StreamEvent(
        committed_delta=committed_delta,
        pending_text="",
        is_final=True,
    )
