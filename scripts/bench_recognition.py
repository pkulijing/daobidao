"""End-to-end recognition, latency, leakage, and ITN benchmark script.

Compares baseline (30s padded + open prompt) vs optimized (unpadded + two-stage
language None gate + <asr_text> rewind + 6s windowed streaming + ITN/formatting)
on the real local Qwen3-ASR-0.6B ONNX model.
"""

from __future__ import annotations

import io
import subprocess
import time
import wave
from pathlib import Path

import numpy as np

from daobidao.postprocess import TextPostProcessor
from daobidao.stt.qwen3 import Qwen3ASRSTT
from daobidao.stt.qwen3._feature import (
    SAMPLE_RATE,
    log_mel_spectrogram,
    pad_or_trim,
)
from daobidao.stt.qwen3._postprocess import parse_asr_output
from daobidao.stt.qwen3._prompt import build_prompt

REPO_ROOT = Path(__file__).resolve().parent.parent
ZH_WAV = REPO_ROOT / "tests" / "fixtures" / "zh.wav"
HOTWORDS = [
    "Kubernetes",
    "TypeScript",
    "PyTorch",
    "GitHub",
    "Claude Code",
    "daobidao",
    "Docker",
    "API",
]


def _to_wav_bytes(audio: np.ndarray) -> bytes:
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _load_16k(path: Path) -> np.ndarray:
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
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32)


def _baseline_transcribe(stt: Qwen3ASRSTT, audio: np.ndarray) -> str:
    runner = stt._runner
    tok = stt._tokenizer
    assert runner is not None and tok is not None
    mel = log_mel_spectrogram(pad_or_trim(audio))
    af = runner.encode_audio(mel)
    pids = tok.encode(build_prompt(af.shape[1]))
    caches = runner.alloc_decoder_caches()
    logits = runner.decoder_step(
        np.array([pids], dtype=np.int64), af, caches, 0
    )
    cur = len(pids)
    gen: list[int] = []
    for _ in range(200):
        nid = int(np.argmax(logits[0, -1]))
        if nid == tok.eos_id:
            break
        gen.append(nid)
        logits = runner.decoder_step(
            np.array([[nid]], dtype=np.int64), af, caches, cur
        )
        cur += 1
    return parse_asr_output(tok.decode(gen, skip_special_tokens=True))


def _stream_transcribe(
    stt: Qwen3ASRSTT, pp: TextPostProcessor, audio: np.ndarray
) -> str:
    state = stt.init_stream_state()
    chunk = 32000
    emitted = ""
    for i in range(0, len(audio), chunk):
        part = audio[i : i + chunk]
        is_last = i + chunk >= len(audio)
        evt = stt.stream_step(part, state, is_last=is_last)
        if evt.committed_delta:
            emitted += pp.process_stream_delta(
                emitted, evt.committed_delta, is_final=evt.is_final
            )
    return emitted


ITN_CORPUS: list[tuple[str, str]] = [
    ("一二三", "123"),
    ("零一二三", "0123"),
    ("幺三八零零一三八零零零", "13800138000"),
    ("九五二七", "9527"),
    ("五零二", "502"),
    ("一百二十三", "123"),
    ("一百零五", "105"),
    ("两百五", "250"),
    ("一百二", "120"),
    ("两千五", "2500"),
    ("一万零五十", "10050"),
    ("一万两千三百", "12300"),
    ("五十万", "50万"),
    ("三点五万", "3.5万"),
    ("两亿", "2亿"),
    ("百分之五十", "50%"),
    ("百分之九十九点九", "99.9%"),
    ("百分之百", "100%"),
    ("千分之五", "5‰"),
    ("三分之一", "1/3"),
    ("十六比九", "16:9"),
    ("二零二六年十二月二十号", "2026年12月20号"),
    ("五月八号", "5月8号"),
    ("下午三点半", "下午 3点半"),
    ("九点十五分", "9点15分"),
    ("九点零五分", "9点05分"),
    ("三点四十", "3点40"),
    ("三点一四", "3.14"),
    ("零点六B", "0.6B"),
    ("一点七B", "1.7B"),
    ("版本三点一二点五", "版本3.12.5"),
    ("负五度", "-5度"),
    ("Python三", "Python 3"),
    ("三到五天", "3 到 5天"),
    ("五块钱", "5块钱"),
    ("三公里", "3公里"),
    ("八GB", "8GB"),
    ("一加一等于二", "1 加 1 等于 2"),
    (
        "先帝创业未半而中道崩殂，今天下三分，益州疲弊，此诚危急存亡之秋也。",
        "先帝创业未半而中道崩殂，今天下三分，益州疲弊，此诚危急存亡之秋也。",
    ),
    ("等一下，慢一点，两个方案", "等一下，慢一点，两个方案"),
    ("三五天或者两三个", "三五天或者两三个"),
    ("我在macos用github写typescript", "我在 macOS 用 GitHub 写 TypeScript"),
]


def main() -> None:
    print("=== Daobidao Recognition & ITN Benchmark (Qwen3-ASR-0.6B) ===")
    stt = Qwen3ASRSTT(variant="0.6B", language_mode="mixed")
    stt.load()
    pp = TextPostProcessor.from_app_config({})

    zh = _load_16k(ZH_WAV)
    en_fl = _load_16k(Path("/usr/share/sounds/alsa/Front_Left.wav"))
    en_fc = _load_16k(Path("/usr/share/sounds/alsa/Front_Center.wav"))
    en_fr = _load_16k(Path("/usr/share/sounds/alsa/Front_Right.wav"))
    en_rl = _load_16k(Path("/usr/share/sounds/alsa/Rear_Left.wav"))
    en_sl = _load_16k(Path("/usr/share/sounds/alsa/Side_Left.wav"))
    sil03 = np.zeros(int(0.3 * SAMPLE_RATE), dtype=np.float32)

    en_seq = np.concatenate(
        [en_fl, sil03, en_fc, sil03, en_fr, sil03, en_rl, sil03, en_sl]
    )
    zh_en_mix = np.concatenate(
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
    en_zh_mix = np.concatenate(
        [en_fl, sil03, en_fc, sil03, zh[: int(4.0 * SAMPLE_RATE)]]
    )
    silence = np.zeros(2 * SAMPLE_RATE, dtype=np.float32)
    noise = (
        np.random.default_rng(0).standard_normal(SAMPLE_RATE).astype(np.float32)
        * 0.05
    )

    # 1. Offline latency comparison on 3s utterance
    clip3 = zh[: 3 * SAMPLE_RATE]
    t0 = time.perf_counter()
    base3 = _baseline_transcribe(stt, clip3)
    t_base3 = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    opt3 = pp.process(stt.transcribe(_to_wav_bytes(clip3)), allow_llm=False)
    t_opt3 = (time.perf_counter() - t0) * 1000
    print(f"\n[Latency 3s zh] baseline={t_base3:.0f}ms ({base3!r})")
    print(f"[Latency 3s zh] optimized={t_opt3:.0f}ms ({opt3!r})")

    # 2. Accuracy comparison (baseline vs optimized offline vs streaming)
    audio_cases = [
        ("zh_full", zh),
        ("en_short_1.4s", en_fl),
        ("en_seq_8.4s", en_seq),
        ("zh_en_mix", zh_en_mix),
        ("en_zh_mix", en_zh_mix),
    ]
    print("\n=== Audio Accuracy Comparison ===")
    for name, wav in audio_cases:
        b = _baseline_transcribe(stt, wav)
        o = pp.process(stt.transcribe(_to_wav_bytes(wav)), allow_llm=False)
        s = _stream_transcribe(stt, pp, wav)
        print(f"\n[{name}]")
        print(f"  baseline : {b!r}")
        print(f"  optimized: {o!r}")
        print(f"  streaming: {s!r}")

    # 3. Hotword leakage test on silence & Gaussian noise
    print("\n=== Hotword Leakage Guard (0.05 Gaussian noise & silence) ===")
    stt.configure(language_mode="mixed", hotwords=HOTWORDS)
    s_off = stt.transcribe(_to_wav_bytes(silence))
    n_off = stt.transcribe(_to_wav_bytes(noise))
    s_str = _stream_transcribe(stt, pp, silence)
    n_str = _stream_transcribe(stt, pp, noise)
    print(f"  silence  offline={s_off!r} streaming={s_str!r}")
    print(f"  noise005 offline={n_off!r} streaming={n_str!r}")
    stt.configure(language_mode="mixed", hotwords=[])

    # 4. ITN & formatting corpus
    print("\n=== ITN & Formatting Corpus ===")
    passed = 0
    for raw, expected in ITN_CORPUS:
        got = pp.process(raw, allow_llm=False)
        ok = got == expected
        if ok:
            passed += 1
        else:
            print(f"  FAIL: {raw!r} -> {got!r} (expected {expected!r})")
    print(f"  Passed: {passed}/{len(ITN_CORPUS)}")
    if passed != len(ITN_CORPUS):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
