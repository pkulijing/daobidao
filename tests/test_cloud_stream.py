"""Unit and loopback WebSocket integration tests for Bailian streaming ASR."""

from __future__ import annotations

import io
import json
import threading
import time
import wave
from unittest.mock import patch

import numpy as np
import pytest
from websockets.sync.client import connect as ws_connect
from websockets.sync.server import serve

from daobidao.__main__ import WhisperInput
from daobidao.stt.cloud import (
    CloudASRConfig,
    CloudASRSTT,
    probe_cloud_connection,
)
from daobidao.stt.cloud_stream import (
    CloudStreamSession,
    _apply_text_holdback,
    _compute_safe_delta,
    _InferenceTextTracker,
    build_dashscope_ws_url,
    float32_to_pcm16_bytes,
    probe_cloud_streaming,
    wav_to_pcm16_bytes,
)


def _loopback_connect(ws_url: str, *, additional_headers, open_timeout):
    return ws_connect(
        ws_url,
        additional_headers=additional_headers,
        open_timeout=open_timeout,
        close_timeout=2.0,
        proxy=None,
    )


def _make_wav(
    duration_s: float = 0.3, sample_rate: int = 16000, channels: int = 1
) -> bytes:
    n_frames = int(sample_rate * duration_s)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * (n_frames * channels))
    return buf.getvalue()


def _wait_for_delta(
    session: CloudStreamSession, expected_substr: str, timeout: float = 3.0
) -> str:
    acc: list[str] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        delta, _ = session.drain()
        if delta:
            acc.append(delta)
            if expected_substr in "".join(acc):
                return "".join(acc)
        time.sleep(0.02)
    raise AssertionError(
        f"did not observe {expected_substr!r}; got {''.join(acc)!r}, "
        f"error={session.error!r}"
    )


# ---------------------------------------------------------------------------
# URL builder & audio / text helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url,expected",
    [
        (
            "https://dashscope.aliyuncs.com/api/v1",
            "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
        ),
        (
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "wss://dashscope-intl.aliyuncs.com/api-ws/v1/inference",
        ),
        (
            "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
            "wss://ws123.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference",
        ),
        (
            "https://dashscope.aliyuncs.com/api-ws/v1/realtime?model=legacy",
            "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
        ),
        (
            "http://127.0.0.1:9000/api/v1",
            "ws://127.0.0.1:9000/api-ws/v1/inference",
        ),
        (
            "ws://127.0.0.1:9001/api-ws/v1/inference",
            "ws://127.0.0.1:9001/api-ws/v1/inference",
        ),
    ],
)
def test_build_dashscope_ws_url(base_url: str, expected: str):
    assert build_dashscope_ws_url(base_url) == expected


@pytest.mark.parametrize(
    "bad_url", ["", "   ", "ftp://example.com", "not-a-url"]
)
def test_build_dashscope_ws_url_rejects_invalid(bad_url: str):
    with pytest.raises(ValueError):
        build_dashscope_ws_url(bad_url)


def test_float32_and_wav_pcm_conversion():
    arr = np.array([-2.0, -1.0, 0.0, 1.0, 2.0], dtype=np.float32)
    pcm = float32_to_pcm16_bytes(arr)
    vals = np.frombuffer(pcm, dtype="<i2")
    assert vals.tolist() == [-32767, -32767, 0, 32767, 32767]
    assert float32_to_pcm16_bytes(np.zeros(0, dtype=np.float32)) == b""

    wav_mono = _make_wav(0.2, sample_rate=16000, channels=1)
    pcm_mono, sr = wav_to_pcm16_bytes(wav_mono)
    assert sr == 16000
    assert len(pcm_mono) == int(16000 * 0.2) * 2

    wav_stereo = _make_wav(0.1, sample_rate=24000, channels=2)
    pcm_stereo, sr2 = wav_to_pcm16_bytes(wav_stereo)
    assert sr2 == 24000
    assert len(pcm_stereo) == int(24000 * 0.1) * 2


def test_safe_delta_and_boundary_holdback():
    assert _compute_safe_delta("", "hello") == "hello"
    assert _compute_safe_delta("hel", "hello") == "lo"
    assert _compute_safe_delta("hello", "hel") == ""
    assert _compute_safe_delta("今天去北京", "今天去了北京玩") == "玩"
    assert _compute_safe_delta("我用macos", "我用 macOS 部署") == " 部署"

    # Hold back trailing English fragment, Chinese numeral, replacement prefix
    assert _apply_text_holdback("我在用py", "thon", ()) == ("我在用", "py")
    assert _apply_text_holdback("增长百分之", "五十", ()) == ("增长", "百分之")
    assert _apply_text_holdback("用苦不乐", "他死", ("苦不乐他死",)) == (
        "用",
        "苦不乐",
    )


def test_inference_text_tracker_lcp_sentence_end_stash_and_heartbeat():
    tr = _InferenceTextTracker()

    def ev(sid, text, end=False, stash_text="", heartbeat=False):
        out = {
            "sentence": {
                "sentence_id": sid,
                "text": text,
                "sentence_end": end,
                "heartbeat": heartbeat,
            }
        }
        if stash_text:
            out["stash"] = {"sentence_id": sid + 1, "text": stash_text}
        return {"payload": {"output": out}}

    # First frame holds everything pending
    assert tr.handle_event(ev(1, "今天天气真不错啊")) == (
        "",
        "今天天气真不错啊",
    )
    # Heartbeat does not clear pending
    assert tr.handle_event(ev(1, "", heartbeat=True)) == (
        "",
        "今天天气真不错啊",
    )
    # Second frame agrees -> commits LCP minus HOLD_TAIL_CHARS=4
    assert tr.handle_event(ev(1, "今天天气真不错啊我们去")) == (
        "今天天气",
        "真不错啊我们去",
    )
    # sentence_end flushes rest and keeps stash only as pending
    assert tr.handle_event(
        ev(1, "今天天气真不错啊我们去吧。", end=True, stash_text="下一句")
    ) == (
        "真不错啊我们去吧。",
        "下一句",
    )
    # Sentence without sentence_end gets flushed on finish_flush()
    assert tr.handle_event(ev(2, "未完待续")) == ("", "未完待续")
    assert tr.finish_flush() == "未完待续"


# ---------------------------------------------------------------------------
# Real loopback WebSocket integration tests
# ---------------------------------------------------------------------------


def test_inference_ws_qwen_audio_full_lifecycle_loopback():
    seen = {
        "headers": {},
        "run_task": None,
        "binary_before_started": False,
        "started_sent": False,
        "audio_bytes": 0,
        "finish_received": False,
    }

    def handler(ws):
        seen["headers"] = {k.lower(): v for k, v in ws.request.headers.items()}
        for msg in ws:
            if isinstance(msg, bytes):
                if not seen["started_sent"]:
                    seen["binary_before_started"] = True
                seen["audio_bytes"] += len(msg)
                if seen["audio_bytes"] == 3200:
                    ws.send(
                        json.dumps(
                            {
                                "header": {"event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "sentence": {
                                            "sentence_id": 1,
                                            "text": "开始测试流式识别",
                                            "sentence_end": False,
                                        }
                                    }
                                },
                            }
                        )
                    )
                    ws.send(
                        json.dumps(
                            {
                                "header": {"event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "sentence": {
                                            "sentence_id": 1,
                                            "text": "开始测试流式识别啦",
                                            "sentence_end": False,
                                        }
                                    }
                                },
                            }
                        )
                    )
                    ws.send(
                        json.dumps(
                            {
                                "header": {"event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "sentence": {
                                            "sentence_id": 1,
                                            "text": "",
                                            "heartbeat": True,
                                        }
                                    }
                                },
                            }
                        )
                    )
            else:
                data = json.loads(msg)
                action = (data.get("header") or {}).get("action")
                if action == "run-task":
                    seen["run_task"] = data
                    ws.send(json.dumps({"header": {"event": "task-started"}}))
                    seen["started_sent"] = True
                elif action == "finish-task":
                    assert data.get("payload") == {"input": {}}
                    seen["finish_received"] = True
                    ws.send(
                        json.dumps(
                            {
                                "header": {"event": "result-generated"},
                                "payload": {
                                    "output": {
                                        "sentence": {
                                            "sentence_id": 1,
                                            "text": "开始测试流式识别啦。",
                                            "sentence_end": True,
                                        },
                                        "stash": {
                                            "sentence_id": 2,
                                            "text": "不应拼接的预览",
                                        },
                                    }
                                },
                            }
                        )
                    )
                    ws.send(json.dumps({"header": {"event": "task-finished"}}))
                    return

    with serve(handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            session = CloudStreamSession(
                ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference",
                model="qwen-audio-4-asr-streaming",
                api_key="sk-inf-test",
                sample_rate=16000,
                timeout_s=5.0,
                language_mode="zh",
                hotwords=["ISBN", "Kubernetes"],
                connect_fn=_loopback_connect,
            )
            session.start()
            session.feed_audio(np.zeros(1600, dtype=np.float32))
            part = _wait_for_delta(session, "开始测试")
            final_delta, _ = session.finish(timeout_s=5.0)
            assert part + final_delta == "开始测试流式识别啦。"
            assert "不应拼接的预览" not in part + final_delta
            assert session.error is None
        finally:
            server.shutdown()

    assert seen["headers"]["authorization"] == "Bearer sk-inf-test"
    assert seen["binary_before_started"] is False
    assert seen["finish_received"] is True
    params = seen["run_task"]["payload"]["parameters"]
    assert params["intermediate_result_enabled"] is True
    assert params["language_hints"] == ["zh"]
    assert params["vocabulary"] == {"ISBN": 4, "Kubernetes": 4}


def test_inference_ws_retries_without_optional_params_on_task_failed():
    seen_params: list[dict] = []
    attempt = {"n": 0}

    def handler(ws):
        for msg in ws:
            if isinstance(msg, bytes):
                continue
            data = json.loads(msg)
            action = (data.get("header") or {}).get("action")
            if action == "run-task":
                attempt["n"] += 1
                params = data["payload"]["parameters"]
                seen_params.append(params)
                if attempt["n"] == 1:
                    ws.send(
                        json.dumps(
                            {
                                "header": {
                                    "event": "task-failed",
                                    "error_code": "INVALID_PARAM",
                                    "error_message": "unsupported vocabulary",
                                }
                            }
                        )
                    )
                    return
                ws.send(json.dumps({"header": {"event": "task-started"}}))
            elif action == "finish-task":
                assert data.get("payload") == {"input": {}}
                ws.send(
                    json.dumps(
                        {
                            "header": {"event": "result-generated"},
                            "payload": {
                                "output": {
                                    "sentence": {
                                        "sentence_id": 1,
                                        "text": "重试成功",
                                        "sentence_end": True,
                                    }
                                }
                            },
                        }
                    )
                )
                ws.send(json.dumps({"header": {"event": "task-finished"}}))
                return

    with serve(handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            session = CloudStreamSession(
                ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference",
                model="qwen-audio-3.1-asr-flash-streaming",
                api_key="sk-retry",
                sample_rate=16000,
                timeout_s=5.0,
                language_mode="en",
                hotwords=["Kubernetes"],
                connect_fn=_loopback_connect,
            )
            session.start()
            session.feed_audio(np.zeros(1600, dtype=np.float32))
            delta, _ = session.finish(timeout_s=5.0)
            assert delta == "重试成功"
            assert session.error is None
        finally:
            server.shutdown()

    assert len(seen_params) == 2
    assert seen_params[0]["intermediate_result_enabled"] is True
    assert seen_params[0]["vocabulary"] == {"Kubernetes": 4}
    assert seen_params[0]["language_hints"] == ["en"]
    assert seen_params[1]["intermediate_result_enabled"] is True
    assert "vocabulary" not in seen_params[1]
    assert "language_hints" not in seen_params[1]


def test_short_audio_abort_close_and_error_redacts_api_key():
    def err_handler(ws):
        for msg in ws:
            if not isinstance(msg, bytes):
                ws.send(
                    json.dumps(
                        {
                            "header": {
                                "event": "task-failed",
                                "error_code": "AUTH",
                                "error_message": "bad key sk-top-secret-999",
                            }
                        }
                    )
                )
                return

    with serve(err_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            ok, msg = probe_cloud_streaming(
                ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference",
                model="qwen-audio-4-asr-streaming",
                api_key="sk-top-secret-999",
                timeout_s=5.0,
                connect_fn=_loopback_connect,
            )
            assert ok is False
            assert "sk-top-secret-999" not in msg
            assert "***" in msg

            stt = CloudASRSTT(
                base_url=f"http://127.0.0.1:{port}/api/v1",
                api_key="sk-top-secret-999",
                model="qwen-audio-4-asr",
            )
            with patch(
                "daobidao.stt.cloud_stream._default_connect",
                side_effect=_loopback_connect,
            ):
                state = stt.init_stream_state(sample_rate=16000)
                evt = stt.stream_step(
                    np.zeros(400, dtype=np.float32), state, is_last=True
                )
                assert evt.is_final is True
                assert evt.committed_delta == ""

                state2 = stt.init_stream_state(sample_rate=16000)
                stt.close_stream_state(state2)
        finally:
            server.shutdown()


def test_whisper_input_cloud_streaming_and_offline_switch_end_to_end(
    monkeypatch, tmp_path
):
    """End-to-end WhisperInput + CloudASRSTT toggling streaming ON <-> OFF."""
    seen_models: list[str] = []

    def ws_handler(ws):
        for msg in ws:
            if isinstance(msg, bytes):
                continue
            data = json.loads(msg)
            action = (data.get("header") or {}).get("action")
            if action == "run-task":
                seen_models.append(data["payload"]["model"])
                ws.send(json.dumps({"header": {"event": "task-started"}}))
            elif action == "finish-task":
                assert data.get("payload") == {"input": {}}
                ws.send(
                    json.dumps(
                        {
                            "header": {"event": "result-generated"},
                            "payload": {
                                "output": {
                                    "sentence": {
                                        "sentence_id": 1,
                                        "text": "我在用macos部署一二三",
                                        "sentence_end": True,
                                    }
                                }
                            },
                        }
                    )
                )
                ws.send(json.dumps({"header": {"event": "task-finished"}}))
                return

    class _FakeRecorder:
        def __init__(self):
            self.sample_rate = 16000
            self.channels = 1
            self.on_level = None
            self.is_recording = False
            self._on_chunk = None

        def probe(self, timeout: float = 0.2) -> None:
            pass

        def set_stream_status_callback(self, cb) -> None:
            pass

        def start(self):
            self.is_recording = True

        def stop(self):
            self.is_recording = False
            return _make_wav(0.3)

        def start_streaming(self, on_chunk):
            self._on_chunk = on_chunk
            self.is_recording = True

        def stop_streaming(self):
            self.is_recording = False

    monkeypatch.setattr(
        "daobidao.postprocess.casing_dict.get_casing_cache_path",
        lambda: tmp_path / "casing_dict.json",
    )
    pasted: list[str] = []
    monkeypatch.setattr("daobidao.__main__.type_text", pasted.append)

    with serve(ws_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            wi = WhisperInput(
                {
                    "engine": "cloud",
                    "cloud": {
                        "base_url": f"http://127.0.0.1:{port}/api/v1",
                        "api_key": "sk-e2e",
                        "model": "qwen-audio-4-asr",
                        "timeout_s": 5.0,
                    },
                    "qwen3": {"streaming_mode": True},
                    "audio": {"sample_rate": 16000, "channels": 1},
                    "sound": {"enabled": False},
                    "tray_status": {"enabled": False},
                    "overlay": {"enabled": False},
                }
            )
            fake_rec = _FakeRecorder()
            wi.recorder = fake_rec
            wi.start_worker()
            try:
                with patch(
                    "daobidao.stt.cloud_stream._default_connect",
                    side_effect=_loopback_connect,
                ):
                    wi._do_key_press()
                    assert wi._stream_chunk_samples == 1600
                    fake_rec._on_chunk(np.zeros(1600, dtype=np.float32))
                    fake_rec._on_chunk(np.zeros(1600, dtype=np.float32))
                    wi._do_key_release()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if wi._event_queue.empty() and not wi._processing:
                            break
                        time.sleep(0.01)
                assert seen_models == ["qwen-audio-4-asr-streaming"]
                assert "".join(pasted) == "我在用 macOS 部署 123"

                # Toggle streaming OFF -> uses offline HTTP model
                pasted.clear()
                wi.on_config_changed({"qwen3.streaming_mode": False})
                with patch(
                    "daobidao.stt.cloud._transcribe_dashscope_native",
                    return_value="离线识别完成",
                ) as mock_off:
                    wi._do_key_press()
                    wi._do_key_release()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if not wi._processing and pasted:
                            break
                        time.sleep(0.01)
                mock_off.assert_called_once()
                assert mock_off.call_args.kwargs["model_name"] == (
                    "qwen-audio-4-asr"
                )
                assert pasted == ["离线识别完成"]
            finally:
                wi.stop_worker(timeout=1.0)
        finally:
            server.shutdown()


def test_probe_cloud_connection_real_loopback_ws():
    def ok_handler(ws):
        for msg in ws:
            if isinstance(msg, bytes):
                continue
            data = json.loads(msg)
            action = (data.get("header") or {}).get("action")
            if action == "run-task":
                ws.send(json.dumps({"header": {"event": "task-started"}}))
            elif action == "finish-task":
                if not isinstance(
                    (data.get("payload") or {}).get("input"), dict
                ):
                    ws.send(
                        json.dumps(
                            {
                                "header": {
                                    "event": "task-failed",
                                    "error_code": "InvalidParameter",
                                    "error_message": "Missing required parameter 'payload.input'!",
                                }
                            }
                        )
                    )
                    return
                ws.send(json.dumps({"header": {"event": "task-finished"}}))
                return

    with serve(ok_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            cfg = CloudASRConfig(
                base_url=f"http://127.0.0.1:{port}/api/v1",
                model="qwen-audio-4-asr",
                timeout_s=5.0,
            )
            with patch(
                "daobidao.stt.cloud_stream._default_connect",
                side_effect=_loopback_connect,
            ):
                ok, msg = probe_cloud_connection(cfg, streaming=True)
            assert ok is True
            assert msg == "qwen-audio-4-asr-streaming (dashscope_ws_inference)"
        finally:
            server.shutdown()


def test_probe_cloud_streaming_timeout_returns_false():
    release = threading.Event()

    def hang_handler(ws):
        for msg in ws:
            if isinstance(msg, bytes):
                continue
            data = json.loads(msg)
            action = (data.get("header") or {}).get("action")
            if action == "run-task":
                ws.send(json.dumps({"header": {"event": "task-started"}}))
            elif action == "finish-task":
                release.wait(timeout=3.0)
                return

    with serve(hang_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            ok, msg = probe_cloud_streaming(
                ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference",
                model="qwen-audio-4-asr-streaming",
                timeout_s=0.4,
                connect_fn=_loopback_connect,
            )
            assert ok is False
            assert "timed out" in msg.lower()
        finally:
            release.set()
            server.shutdown()


def test_probe_cloud_streaming_close_ok_without_task_finished_returns_false():
    def close_early_handler(ws):
        for msg in ws:
            if isinstance(msg, bytes):
                continue
            data = json.loads(msg)
            action = (data.get("header") or {}).get("action")
            if action == "run-task":
                ws.send(json.dumps({"header": {"event": "task-started"}}))
            elif action == "finish-task":
                return

    with serve(close_early_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            ok, msg = probe_cloud_streaming(
                ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference",
                model="qwen-audio-4-asr-streaming",
                timeout_s=3.0,
                connect_fn=_loopback_connect,
            )
            assert ok is False
            assert "task-finished" in msg
        finally:
            server.shutdown()


def test_retry_does_not_trigger_on_auth_or_timeout_and_respects_budget():
    auth_attempts = 0

    def auth_handler(ws):
        nonlocal auth_attempts
        for msg in ws:
            if isinstance(msg, bytes):
                continue
            auth_attempts += 1
            ws.send(
                json.dumps(
                    {
                        "header": {
                            "event": "task-failed",
                            "error_code": "InvalidApiKey",
                            "error_message": "invalid api key",
                        }
                    }
                )
            )
            return

    with serve(auth_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            ok, msg = probe_cloud_streaming(
                ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference",
                model="qwen-audio-3.1-asr-flash-streaming",
                language_mode="zh",
                hotwords=["CUDA"],
                timeout_s=3.0,
                connect_fn=_loopback_connect,
            )
            assert ok is False
            assert "InvalidApiKey" in msg
            assert auth_attempts == 1
        finally:
            server.shutdown()

    timeout_attempts = 0
    release = threading.Event()

    def silent_handler(ws):
        nonlocal timeout_attempts
        for msg in ws:
            if isinstance(msg, bytes):
                continue
            timeout_attempts += 1
            release.wait(timeout=3.0)
            return

    with serve(silent_handler, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            started = time.monotonic()
            session = CloudStreamSession(
                ws_url=f"ws://127.0.0.1:{port}/api-ws/v1/inference",
                model="qwen-audio-3.1-asr-flash-streaming",
                language_mode="zh",
                hotwords=["CUDA"],
                timeout_s=0.4,
                connect_fn=_loopback_connect,
            )
            session.start()
            # Wait for sender thread to finish without finish() cutting it
            assert session._send_thread is not None
            session._send_thread.join(timeout=3.0)
            elapsed = time.monotonic() - started
            assert timeout_attempts == 1
            assert elapsed < 1.5
            assert session.error is not None
        finally:
            release.set()
            server.shutdown()


def test_attempt1_late_close_error_does_not_poison_attempt2_retry():
    attempt = 0

    class _FakeWS:
        def __init__(self, idx: int):
            self.idx = idx
            self.closed = False
            self._events: list[str | Exception] = []
            self._cv = threading.Condition()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

        def close(self):
            with self._cv:
                self.closed = True
                self._cv.notify_all()

        def send(self, payload):
            if isinstance(payload, bytes):
                return
            data = json.loads(payload)
            action = (data.get("header") or {}).get("action")
            with self._cv:
                if action == "run-task":
                    if self.idx == 1:
                        self._events.append(
                            json.dumps(
                                {
                                    "header": {
                                        "event": "task-failed",
                                        "error_code": "INVALID_PARAM",
                                        "error_message": "bad vocabulary",
                                    }
                                }
                            )
                        )
                    else:
                        self._events.append(
                            json.dumps({"header": {"event": "task-started"}})
                        )
                elif action == "finish-task":
                    self._events.append(
                        json.dumps({"header": {"event": "task-finished"}})
                    )
                self._cv.notify_all()

        def recv(self, timeout=0.2):
            with self._cv:
                if not self._events and not self.closed:
                    self._cv.wait(timeout=timeout)
                if self._events:
                    ev = self._events.pop(0)
                    if isinstance(ev, Exception):
                        raise ev
                    return ev
                if self.closed:
                    raise RuntimeError("late abnormal close on attempt 1")
                raise TimeoutError

    ws_list: list[_FakeWS] = []

    def fake_connect(_url, *, additional_headers, open_timeout):
        nonlocal attempt
        attempt += 1
        ws = _FakeWS(attempt)
        ws_list.append(ws)
        return ws

    # Also test receiver abnormal close directly before task-started when
    # server drops connection after sending INVALID_PARAM-like error.
    orig_recv = _FakeWS.recv

    def racing_recv(self, timeout=0.2):
        res = orig_recv(self, timeout=timeout)
        if self.idx == 1 and "task-failed" in res:
            # Enqueue an abnormal close right after task-failed so recv hits it
            # while init_ok is still False.
            raise RuntimeError("abnormal close during init")
        return res

    with patch.object(_FakeWS, "recv", racing_recv):
        ok, msg = probe_cloud_streaming(
            ws_url="ws://127.0.0.1:9999/api-ws/v1/inference",
            model="qwen-audio-3.1-asr-flash-streaming",
            hotwords=["Kubernetes"],
            timeout_s=3.0,
            connect_fn=fake_connect,
        )
    # Since racing_recv threw before returning task-failed, it's a non-retryable
    # transport failure during init; verify only 1 attempt and clean error.
    assert ok is False
    assert "abnormal close during init" in msg
    assert attempt == 1

    # Now test: Attempt 1 returns task-failed (INVALID_PARAM) AND throws late
    # abnormal close on next recv() while Attempt 1 is still winding down.
    attempt = 0
    delivered_failed = False

    def late_close_recv(self, timeout=0.2):
        nonlocal delivered_failed
        if self.idx == 1 and not delivered_failed:
            delivered_failed = True
            return json.dumps(
                {
                    "header": {
                        "event": "task-failed",
                        "error_code": "INVALID_PARAM",
                        "error_message": "bad vocabulary",
                    }
                }
            )
        if self.idx == 1:
            raise RuntimeError("late abnormal close on attempt 1")
        return orig_recv(self, timeout=timeout)

    with patch.object(_FakeWS, "recv", late_close_recv):
        ok, _ = probe_cloud_streaming(
            ws_url="ws://127.0.0.1:9999/api-ws/v1/inference",
            model="qwen-audio-3.1-asr-flash-streaming",
            hotwords=["Kubernetes"],
            timeout_s=3.0,
            connect_fn=fake_connect,
        )
    assert ok is True
    assert attempt == 2


def test_open_and_init_send_error_cleans_up_ws_and_recv_thread():
    exited = threading.Event()
    ws_holder: list[object] = []

    class _SendBoomWS:
        def __init__(self):
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.closed = True
            exited.set()

        def close(self):
            self.closed = True
            exited.set()

        def send(self, _payload):
            raise RuntimeError("send boom")

        def recv(self, timeout=0.2):
            if self.closed:
                raise RuntimeError("closed")
            time.sleep(min(timeout, 0.05))
            raise TimeoutError

    def fake_connect(_url, *, additional_headers, open_timeout):
        ws = _SendBoomWS()
        ws_holder.append(ws)
        return ws

    ok, msg = probe_cloud_streaming(
        ws_url="ws://127.0.0.1:9999/api-ws/v1/inference",
        model="qwen-audio-4-asr-streaming",
        timeout_s=2.0,
        connect_fn=fake_connect,
    )
    assert ok is False
    assert "send boom" in msg
    assert exited.wait(timeout=1.0)


def test_abort_during_connect_does_not_send_run_task():
    connect_entered = threading.Event()
    release_connect = threading.Event()
    sent_messages: list[object] = []
    closed = threading.Event()

    class _SlowWS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            closed.set()

        def close(self):
            closed.set()

        def send(self, payload):
            sent_messages.append(payload)

        def recv(self, timeout=0.2):
            raise TimeoutError

    def slow_connect(_url, *, additional_headers, open_timeout):
        connect_entered.set()
        release_connect.wait(timeout=3.0)
        return _SlowWS()

    session = CloudStreamSession(
        ws_url="ws://127.0.0.1:9999/api-ws/v1/inference",
        model="qwen-audio-4-asr-streaming",
        timeout_s=3.0,
        connect_fn=slow_connect,
    )
    session.start()
    assert connect_entered.wait(timeout=1.0)
    session.abort()
    release_connect.set()
    assert session._send_thread is not None
    session._send_thread.join(timeout=2.0)
    assert sent_messages == []
    assert closed.is_set()
    assert session._active_ws is None


def test_abort_shuts_down_socket_when_send_blocks():
    import socket as _socket

    send_entered = threading.Event()
    unblock_send = threading.Event()
    shutdown_calls: list[int] = []

    class _FakeSock:
        def shutdown(self, how: int):
            shutdown_calls.append(how)
            unblock_send.set()

    class _BlockedSendWS:
        def __init__(self):
            self.socket = _FakeSock()
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.closed = True

        def close(self):
            # Simulate websockets protocol_mutex wait if socket wasn't shut down
            unblock_send.wait(timeout=3.0)
            self.closed = True

        def send(self, payload):
            if isinstance(payload, bytes):
                send_entered.set()
                unblock_send.wait(timeout=3.0)
                raise OSError("socket shut down")
            # run-task succeeds
            return

        def recv(self, timeout=0.2):
            if not getattr(self, "_started_sent", False):
                self._started_sent = True
                return json.dumps({"header": {"event": "task-started"}})
            if self.closed:
                raise OSError("closed")
            time.sleep(min(timeout, 0.05))
            raise TimeoutError

    session = CloudStreamSession(
        ws_url="ws://127.0.0.1:9999/api-ws/v1/inference",
        model="qwen-audio-4-asr-streaming",
        timeout_s=3.0,
        connect_fn=lambda *_a, **_k: _BlockedSendWS(),
    )
    session.start()
    session.feed_pcm_bytes(b"\x00\x00" * 1600, 1600)
    assert send_entered.wait(timeout=1.5)
    t0 = time.monotonic()
    session.abort()
    elapsed = time.monotonic() - t0
    assert shutdown_calls == [_socket.SHUT_RDWR]
    assert elapsed < 1.5
