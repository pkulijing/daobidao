"""Tests for Qwen3-ASR accuracy, speed, safety, and provider upgrades."""

from __future__ import annotations

import io
import subprocess
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from daobidao.stt.qwen3._feature import (
    SAMPLE_RATE,
    compute_raw_log_mel,
    log_mel_spectrogram,
    normalize_log_mel,
    split_long_audio,
    trim_silence,
)
from daobidao.stt.qwen3._onnx_runner import resolve_providers
from daobidao.stt.qwen3._postprocess import is_hotword_echo, is_repetition_loop
from daobidao.stt.qwen3._prompt import format_hotwords_prompt
from daobidao.stt.qwen3.qwen3_asr import (
    Qwen3ASRSTT,
    _join_segments,
)


def _float_to_wav_bytes(audio: np.ndarray) -> bytes:
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _load_alsa_16k(name: str) -> np.ndarray | None:
    path = Path("/usr/share/sounds/alsa") / name
    if not path.exists():
        return None
    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return np.frombuffer(proc.stdout, dtype=np.float32)


# --- Audio utilities ---


def test_raw_and_normalize_match_log_mel_spectrogram():
    rng = np.random.default_rng(7)
    audio = rng.standard_normal(SAMPLE_RATE).astype(np.float32) * 0.1
    ref = log_mel_spectrogram(audio)
    raw = compute_raw_log_mel(audio)
    rebuilt = normalize_log_mel(raw)
    np.testing.assert_allclose(rebuilt, ref, rtol=1e-6, atol=1e-6)


def test_trim_silence_returns_empty_for_digital_silence():
    silence = np.zeros(SAMPLE_RATE * 2, dtype=np.float32)
    assert trim_silence(silence).size == 0
    assert trim_silence(np.zeros(0, dtype=np.float32)).size == 0


def test_trim_silence_strips_edges_keeps_speech_and_margins():
    lead = np.zeros(SAMPLE_RATE, dtype=np.float32)
    tone = (
        np.sin(np.linspace(0, 440 * 2 * np.pi, SAMPLE_RATE)).astype(np.float32)
        * 0.2
    )
    trail = np.zeros(SAMPLE_RATE, dtype=np.float32)
    trimmed = trim_silence(np.concatenate([lead, tone, trail]))
    # 1s speech + ~0.2s margin on each side ≈ 1.4s
    assert 1.3 * SAMPLE_RATE <= trimmed.size <= 1.5 * SAMPLE_RATE


def test_split_long_audio_splits_at_quiet_gap():
    rng = np.random.default_rng(1)
    loud = rng.standard_normal(SAMPLE_RATE * 22).astype(np.float32) * 0.2
    quiet = np.zeros(int(SAMPLE_RATE * 0.5), dtype=np.float32)
    tail = rng.standard_normal(SAMPLE_RATE * 10).astype(np.float32) * 0.2
    audio = np.concatenate([loud, quiet, tail])
    segs = split_long_audio(audio, max_sec=25.0)
    assert len(segs) == 2
    assert sum(s.size for s in segs) == audio.size
    # Split landed inside the quiet gap (22.0..22.5s)
    assert 22.0 * SAMPLE_RATE <= segs[0].size <= 22.6 * SAMPLE_RATE
    short_segs = split_long_audio(loud[:SAMPLE_RATE], max_sec=25.0)
    assert len(short_segs) == 1
    assert np.array_equal(short_segs[0], loud[:SAMPLE_RATE])
    assert split_long_audio(np.zeros(0, dtype=np.float32)) == []


# --- Prompt, repetition, hotword echo ---


def test_format_hotwords_prompt_dedup_and_caps():
    out = format_hotwords_prompt(
        ["Kubernetes, TypeScript", "kubernetes\nPyTorch", "API"]
    )
    assert out == "Kubernetes, TypeScript, PyTorch, API"
    assert format_hotwords_prompt([]) == ""
    assert format_hotwords_prompt("a, b, c, d", max_items=2) == "a, b"
    assert format_hotwords_prompt("longterm1, longterm2", max_chars=10) == (
        "longterm1"
    )


def test_is_repetition_loop():
    assert is_repetition_loop([1, 2, 3, 4]) is False
    assert is_repetition_loop([9] * 8) is True
    assert is_repetition_loop([10, 20] * 5) is True
    assert is_repetition_loop([1, 2, 3] * 5) is True
    assert is_repetition_loop([1, 2, 3, 4] * 4) is False


def test_is_hotword_echo():
    hw = ["Kubernetes", "TypeScript", "PyTorch", "GitHub"]
    assert is_hotword_echo("Kubernetes, TypeScript, PyTorch, GitHub", hw)
    assert is_hotword_echo("Kubernetes, TypeScript, PyTorch.", hw)
    assert is_hotword_echo("我今天用 Kubernetes 部署项目", hw) is False
    assert is_hotword_echo("Kubernetes", hw) is False
    assert is_hotword_echo("", hw) is False


def test_join_segments():
    assert _join_segments([]) == ""
    assert _join_segments(["hello", "world"]) == "hello world"
    assert _join_segments(["你好。", "世界。"]) == "你好。世界。"


# --- Provider resolution & local cache ---


def test_resolve_providers():
    with patch(
        "daobidao.stt.qwen3._onnx_runner.ort.get_available_providers",
        return_value=["CUDAExecutionProvider", "CPUExecutionProvider"],
    ):
        assert resolve_providers("cpu", variant="1.7B") == [
            "CPUExecutionProvider"
        ]
        assert resolve_providers("auto", variant="0.6B") == [
            "CPUExecutionProvider"
        ]
        assert resolve_providers("auto", variant="1.7B") == [
            "CUDAExecutionProvider",
            "CPUExecutionProvider",
        ]
        assert resolve_providers("cuda", variant="0.6B") == [
            "CUDAExecutionProvider",
            "CPUExecutionProvider",
        ]
        assert resolve_providers("coreml", variant="0.6B") == [
            "CPUExecutionProvider"
        ]
    with patch(
        "daobidao.stt.qwen3._onnx_runner.ort.get_available_providers",
        return_value=["CoreMLExecutionProvider", "CPUExecutionProvider"],
    ):
        assert resolve_providers("coreml", variant="0.6B") == [
            "CoreMLExecutionProvider",
            "CPUExecutionProvider",
        ]
    with patch(
        "daobidao.stt.qwen3._onnx_runner.ort.get_available_providers",
        return_value=["CPUExecutionProvider"],
    ):
        assert resolve_providers("cuda", variant="0.6B") == [
            "CPUExecutionProvider"
        ]
        assert resolve_providers("auto", variant="1.7B") == [
            "CPUExecutionProvider"
        ]


def test_onnx_runner_falls_back_to_cpu_on_provider_error(tmp_path: Path):
    from daobidao.stt.qwen3._onnx_runner import Qwen3ONNXRunner

    calls: list[list[str]] = []

    class FakeSession:
        def __init__(self, path, sess_options=None, providers=None):
            self._providers = list(providers or [])
            calls.append(list(self._providers))
            if self._providers and self._providers[0] != "CPUExecutionProvider":
                raise RuntimeError("cuda init failed")

        def get_providers(self):
            return list(self._providers)

        def get_inputs(self):
            class _CacheInp:
                name = "cache_key_0"
                shape = (1, 1200, 8, 128)

            class _AudioInp:
                name = "audio_features"
                shape = (1, 1, 1024)

            return [_CacheInp(), _AudioInp()]

        def get_outputs(self):
            class _Out:
                name = "hidden"
                shape = (1, 1, 1024)

            return [_Out()]

    with patch(
        "daobidao.stt.qwen3._onnx_runner.ort.InferenceSession",
        side_effect=FakeSession,
    ):
        runner = Qwen3ONNXRunner(
            tmp_path,
            providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
        )
    assert runner.active_providers == ["CPUExecutionProvider"]
    assert calls[0] == ["CUDAExecutionProvider", "CPUExecutionProvider"]
    assert calls[-1] == ["CPUExecutionProvider"]

    with (
        patch(
            "daobidao.stt.qwen3._onnx_runner.ort.InferenceSession",
            side_effect=RuntimeError("cpu init failed"),
        ),
        pytest.raises(RuntimeError, match="cpu init failed"),
    ):
        Qwen3ONNXRunner(tmp_path, providers=["CPUExecutionProvider"])


def test_configure_validates_language_mode():
    stt = Qwen3ASRSTT(variant="0.6B", language_mode="mixed")
    stt.configure(language_mode="zh", hotwords=["PyTorch"])
    assert stt.language_mode == "zh"
    assert stt.hotwords == ["PyTorch"]
    with pytest.raises(ValueError, match="language_mode"):
        Qwen3ASRSTT(language_mode="invalid")
    with pytest.raises(ValueError, match="language_mode"):
        stt.configure(language_mode="invalid")


def test_two_stage_gate_and_pad_id_stop():
    """Mock test: verifies language None rejection and <|endoftext|> stop."""
    stt = Qwen3ASRSTT(variant="0.6B", language_mode="mixed", hotwords=["API"])

    class Tok:
        eos_id = 151645
        pad_id = 151643
        asr_text_id = 151704

        def encode(self, text):
            if text == " None":
                return [2240]
            return [1, 2, 3]

        def decode(self, ids, skip_special_tokens=True):
            return "ok"

    # Case 1: language None -> returns ""
    seq_none = [11528, 2240]
    idx = {"i": 0}

    class Runner:
        max_total_len = 1200

        def encode_audio(self, mel):
            return np.zeros((1, 10, 1024), dtype=np.float32)

        def alloc_decoder_caches(self):
            return [np.zeros((1, 1200, 1, 1), dtype=np.float32)]

        def decoder_step(self, input_ids, af, caches, cur_len):
            logits = np.zeros((1, input_ids.shape[1], 160000), dtype=np.float32)
            tok_id = seq_none[min(idx["i"], len(seq_none) - 1)]
            logits[0, -1, tok_id] = 5.0
            idx["i"] += 1
            return logits

    stt._runner = Runner()  # type: ignore[assignment]
    stt._tokenizer = Tok()  # type: ignore[assignment]
    tone = np.sin(np.linspace(0, 100, SAMPLE_RATE)).astype(np.float32) * 0.2
    assert stt.transcribe(_float_to_wav_bytes(tone)) == ""

    # Case 2: speech passes gate, stops on pad_id (<|endoftext|>)
    seq_ok = [11528, 8453, 500, 151643]
    idx["i"] = 0
    seq_none[:] = seq_ok
    assert stt.transcribe(_float_to_wav_bytes(tone)) == "ok"


# --- Real 0.6B end-to-end tests ---


def test_real_0_6b_english_mixed_and_hotword_leakage(stt_0_6b: Qwen3ASRSTT):
    en_fl = _load_alsa_16k("Front_Left.wav")
    en_fc = _load_alsa_16k("Front_Center.wav")
    en_fr = _load_alsa_16k("Front_Right.wav")
    if en_fl is None or en_fc is None or en_fr is None:
        pytest.skip("ALSA English wav fixtures unavailable")

    zh_wav = Path(__file__).parent / "fixtures" / "zh.wav"
    with wave.open(str(zh_wav), "rb") as wf:
        zh = (
            np.frombuffer(
                wf.readframes(wf.getnframes()), dtype=np.int16
            ).astype(np.float32)
            / 32768.0
        )
    sil03 = np.zeros(int(0.3 * SAMPLE_RATE), dtype=np.float32)
    hotwords = [
        "Kubernetes",
        "TypeScript",
        "PyTorch",
        "GitHub",
        "daobidao",
        "Docker",
    ]
    stt_0_6b.configure(language_mode="mixed", hotwords=hotwords)
    try:
        # Short 1.4s English clip must be recognized (not language None!)
        en_out = stt_0_6b.transcribe(_float_to_wav_bytes(en_fl))
        assert "front" in en_out.lower() and "left" in en_out.lower()

        # Mixed Chinese -> English -> Chinese -> English
        cs_seq = np.concatenate(
            [
                zh[: int(3.2 * SAMPLE_RATE)],
                sil03,
                en_fl,
                sil03,
                en_fc,
                sil03,
                zh[int(3.2 * SAMPLE_RATE) : int(6.5 * SAMPLE_RATE)],
                sil03,
                en_fr,
            ]
        )
        cs_out = stt_0_6b.transcribe(_float_to_wav_bytes(cs_seq))
        assert "先帝" in cs_out
        assert "front" in cs_out.lower()
        assert "center" in cs_out.lower()
        assert "right" in cs_out.lower()

        # Mixed English -> Chinese
        ec_seq = np.concatenate(
            [en_fl, sil03, en_fc, sil03, zh[: int(4.0 * SAMPLE_RATE)]]
        )
        ec_out = stt_0_6b.transcribe(_float_to_wav_bytes(ec_seq))
        assert "front" in ec_out.lower()
        assert "center" in ec_out.lower()
        assert "先帝" in ec_out
    finally:
        stt_0_6b.configure(language_mode="mixed", hotwords=[])


def test_real_0_6b_hotword_leakage_synthetic(stt_0_6b: Qwen3ASRSTT):
    """Pure synthetic silence and noise test — never depends on ALSA wavs."""
    hotwords = [
        "Kubernetes",
        "TypeScript",
        "PyTorch",
        "GitHub",
        "daobidao",
        "Docker",
    ]
    stt_0_6b.configure(language_mode="mixed", hotwords=hotwords)
    try:
        silence = np.zeros(SAMPLE_RATE * 2, dtype=np.float32)
        noise = (
            np.random.default_rng(0)
            .standard_normal(SAMPLE_RATE)
            .astype(np.float32)
            * 0.05
        )
        assert stt_0_6b.transcribe(_float_to_wav_bytes(silence)) == ""
        assert stt_0_6b.transcribe(_float_to_wav_bytes(noise)) == ""
    finally:
        stt_0_6b.configure(language_mode="mixed", hotwords=[])
