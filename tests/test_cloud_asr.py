"""Tests for Alibaba Cloud Bailian Qwen-Audio ASR backend (mocked HTTP)."""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import wave
from unittest.mock import patch

import pytest

from daobidao.stt.cloud import (
    BAILIAN_MODEL_PROFILES,
    DEFAULT_CLOUD_BASE_URL,
    DEFAULT_CLOUD_MODEL,
    DEFAULT_CLOUD_TIMEOUT_S,
    CloudASRConfig,
    CloudASRSTT,
    CloudHTTPError,
    build_dashscope_native_url,
    get_model_profile,
    normalize_cloud_model,
    probe_cloud_connection,
)


class _FakeHTTPResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _make_wav(duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
    n_frames = int(sample_rate * duration_s)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * n_frames)
    return buf.getvalue()


def _make_http_error(
    url: str, code: int, reason: str, body: bytes = b""
) -> urllib.error.HTTPError:
    fp = io.BytesIO(body) if body else None
    return urllib.error.HTTPError(
        url,
        code,
        reason,
        {},
        fp,  # type: ignore[arg-type]
    )


# --- Model profiles & normalization ---


def test_bailian_model_profiles():
    assert set(BAILIAN_MODEL_PROFILES) == {
        "qwen-audio-3.1-asr-flash",
        "qwen-audio-4-asr",
    }
    p3 = get_model_profile("qwen-audio-3.1-asr-flash")
    assert p3.offline_model == "qwen-audio-3.1-asr-flash"
    assert p3.streaming_model == "qwen-audio-3.1-asr-flash-streaming"
    p4 = get_model_profile("qwen-audio-4-asr")
    assert p4.offline_model == "qwen-audio-4-asr"
    assert p4.streaming_model == "qwen-audio-4-asr-streaming"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, "qwen-audio-3.1-asr-flash"),
        ("", "qwen-audio-3.1-asr-flash"),
        ("qwen3-asr-flash", "qwen-audio-3.1-asr-flash"),
        ("whisper-large-v3-turbo", "qwen-audio-3.1-asr-flash"),
        ("qwen-audio-3.1-asr-flash", "qwen-audio-3.1-asr-flash"),
        ("qwen-audio-3.1-asr-flash-streaming", "qwen-audio-3.1-asr-flash"),
        ("qwen-audio-3.1-asr-flash-message", "qwen-audio-3.1-asr-flash"),
        ("  Qwen-Audio-4-ASR  ", "qwen-audio-4-asr"),
        ("qwen-audio-4-asr-streaming", "qwen-audio-4-asr"),
        ("qwen-audio-4-asr-2026-01", "qwen-audio-4-asr"),
    ],
)
def test_normalize_cloud_model(raw, expected):
    assert normalize_cloud_model(raw) == expected


# --- URL builder ---


@pytest.mark.parametrize(
    "base_url,expected",
    [
        (
            "https://dashscope.aliyuncs.com/api/v1",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1/",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://ws123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
            "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "ws://127.0.0.1:9000/api-ws/v1/realtime?model=foo",
            "http://127.0.0.1:9000/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://dashscope-intl.aliyuncs.com",
            "https://dashscope-intl.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
    ],
)
def test_build_dashscope_native_url(base_url: str, expected: str):
    assert build_dashscope_native_url(base_url) == expected


@pytest.mark.parametrize(
    "bad_url", ["", "   ", "ftp://example.com", "not-a-url"]
)
def test_build_dashscope_native_url_rejects_invalid(bad_url: str):
    with pytest.raises(ValueError):
        build_dashscope_native_url(bad_url)


# --- CloudASRConfig ---


def test_config_defaults_normalization_and_ignores_legacy_keys():
    cfg = CloudASRConfig.from_dict(None)
    assert cfg.base_url == DEFAULT_CLOUD_BASE_URL
    assert cfg.api_key == ""
    assert cfg.model == DEFAULT_CLOUD_MODEL
    assert cfg.timeout_s == DEFAULT_CLOUD_TIMEOUT_S
    assert cfg.language_mode == "mixed"
    assert cfg.hotwords == []

    cfg2 = CloudASRConfig.from_dict(
        {
            "base_url": None,
            "api_key": None,
            "model": "qwen-audio-4-asr-streaming",
            "streaming_model": "ignored-legacy",
            "api_style": "chat_completions",
            "timeout_s": None,
            "language_mode": None,
            "hotwords": "PyTorch, Kubernetes\npytorch, daobidao",
        }
    )
    assert cfg2.base_url == DEFAULT_CLOUD_BASE_URL
    assert cfg2.api_key == ""
    assert cfg2.model == "qwen-audio-4-asr"
    assert cfg2.timeout_s == DEFAULT_CLOUD_TIMEOUT_S
    assert cfg2.language_mode == "mixed"
    assert cfg2.hotwords == ["PyTorch", "Kubernetes", "daobidao"]


def test_config_clamps_timeout_and_sanitizes_language():
    assert CloudASRConfig.from_dict({"timeout_s": "oops"}).timeout_s == 15.0
    assert CloudASRConfig.from_dict({"timeout_s": float("nan")}).timeout_s == (
        15.0
    )
    assert CloudASRConfig.from_dict({"timeout_s": float("inf")}).timeout_s == (
        15.0
    )
    assert CloudASRConfig.from_dict({"timeout_s": 0.1}).timeout_s == 1.0
    assert CloudASRConfig.from_dict({"timeout_s": 999}).timeout_s == 120.0
    assert CloudASRConfig.from_dict({"language_mode": "fr"}).language_mode == (
        "mixed"
    )


# --- DashScope native HTTP path ---


def test_dashscope_native_payload_and_response():
    wav = _make_wav(0.3, sample_rate=24000)
    stt = CloudASRSTT(
        base_url="https://ws123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        api_key="sk-native",
        model="qwen-audio-4-asr",
        language_mode="zh",
        hotwords=["ISBN", "Kubernetes"],
    )
    captured = {}

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["timeout"] = timeout
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeHTTPResponse(
            json.dumps(
                {
                    "sentence": {"text": "  你好 ISBN  "},
                    "text": "  你好 ISBN  ",
                },
                ensure_ascii=False,
            ).encode("utf-8")
        )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        out = stt.transcribe(wav)

    assert out == "你好 ISBN"
    assert captured["url"] == (
        "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    )
    assert captured["auth"] == "Bearer sk-native"
    assert captured["timeout"] == DEFAULT_CLOUD_TIMEOUT_S
    payload = captured["payload"]
    assert payload["model"] == "qwen-audio-4-asr"
    assert payload["input"]["messages"][0] == {
        "role": "system",
        "content": [{"text": "ISBN, Kubernetes"}],
    }
    expected_b64 = base64.b64encode(wav).decode("ascii")
    assert payload["input"]["messages"][1] == {
        "role": "user",
        "content": [{"audio": f"data:audio/wav;base64,{expected_b64}"}],
    }
    assert payload["parameters"] == {
        "format": "wav",
        "sample_rate": 24000,
        "asr_options": {"language": "zh"},
    }


def test_dashscope_native_mixed_mode_omits_asr_options():
    wav = _make_wav(0.3, sample_rate=16000)
    stt = CloudASRSTT(
        model="qwen-audio-3.1-asr-flash-streaming",
        language_mode="mixed",
    )
    captured = {}

    def fake_urlopen(req, timeout):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeHTTPResponse(
            json.dumps({"text": "ok"}, ensure_ascii=False).encode("utf-8")
        )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert stt.transcribe(wav) == "ok"

    assert captured["payload"]["model"] == "qwen-audio-3.1-asr-flash"
    assert captured["payload"]["parameters"] == {
        "format": "wav",
        "sample_rate": 16000,
    }
    assert len(captured["payload"]["input"]["messages"]) == 1


@pytest.mark.parametrize(
    "body,expected",
    [
        ({"sentence": {"text": "你好"}, "text": "你好"}, "你好"),
        ({"text": "", "sentence": {"text": "仅句内"}}, "仅句内"),
        (
            {"output": {"sentence": {"text": "输出内"}, "text": "输出内"}},
            "输出内",
        ),
        (
            {
                "output": {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": [{"text": "块1"}, {"text": "块2"}]
                            },
                        }
                    ]
                }
            },
            "块1块2",
        ),
        (
            {
                "output": {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": "  纯文本  "},
                        }
                    ]
                }
            },
            "纯文本",
        ),
        ({"sentence": {"text": ""}}, ""),
        ({"output": {"text": ""}}, ""),
        ({"output": {"sentence": {"text": "   "}}}, ""),
    ],
)
def test_dashscope_native_response_shapes(body, expected):
    wav = _make_wav(0.3)
    stt = CloudASRSTT(model="qwen-audio-4-asr")
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(raw)):
        assert stt.transcribe(wav) == expected


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"status": "ok"},
        {"output": "not-a-dict"},
        {"output": {"choices": ["not-a-dict"]}},
        {
            "output": {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": [{"text": "截断"}]},
                    }
                ]
            }
        },
        {
            "output": {
                "choices": [
                    {
                        "finish_reason": "content_filter",
                        "message": {"content": ""},
                    }
                ]
            }
        },
        {"sentence": {"text": None}, "text": None},
    ],
)
def test_dashscope_native_rejects_malformed_or_incomplete_responses(body):
    wav = _make_wav(0.3)
    stt = CloudASRSTT(model="qwen-audio-4-asr")
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    with (
        patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(raw)),
        pytest.raises(ValueError),
    ):
        stt.transcribe(wav)


def test_dashscope_native_silence_no_words_returns_empty_and_probe_ok():
    wav = _make_wav(0.3)
    url = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    no_words_body = json.dumps(
        {
            "request_id": "req-1",
            "code": "CLIENT_ERROR",
            "message": "ASR_RESPONSE_HAVE_NO_WORDS",
        }
    ).encode("utf-8")

    stt = CloudASRSTT(model="qwen-audio-4-asr", language_mode="zh")
    calls = 0

    def fake_urlopen(req, timeout):
        nonlocal calls
        calls += 1
        raise _make_http_error(url, 400, "Bad Request", no_words_body)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert stt.transcribe(wav) == ""
    assert calls == 1

    cfg = CloudASRConfig(model="qwen-audio-4-asr")
    with patch(
        "urllib.request.urlopen",
        side_effect=_make_http_error(url, 400, "Bad Request", no_words_body),
    ):
        ok, msg = probe_cloud_connection(cfg)
    assert ok is True
    assert msg == "qwen-audio-4-asr (dashscope_native)"


def test_dashscope_native_real_400_preserves_detail_without_double_read():
    wav = _make_wav(0.3)
    url = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    err_body = json.dumps(
        {
            "request_id": "req-2",
            "code": "UNSUPPORTED_FORMAT",
            "message": "format is empty",
        }
    ).encode("utf-8")

    stt = CloudASRSTT(model="qwen-audio-4-asr")
    with (
        patch(
            "urllib.request.urlopen",
            side_effect=_make_http_error(url, 400, "Bad Request", err_body),
        ),
        pytest.raises(CloudHTTPError) as exc_info,
    ):
        stt.transcribe(wav)
    assert "400" in str(exc_info.value)
    assert "format is empty" in str(exc_info.value)

    cfg = CloudASRConfig(model="qwen-audio-4-asr")
    with patch(
        "urllib.request.urlopen",
        side_effect=_make_http_error(url, 400, "Bad Request", err_body),
    ):
        ok, msg = probe_cloud_connection(cfg)
    assert ok is False
    assert msg == "HTTP 400: Bad Request - format is empty"


@pytest.mark.parametrize("status_code", [400, 422])
def test_dashscope_native_retries_without_asr_options_respecting_budget(
    status_code: int,
):
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        model="qwen-audio-4-asr",
        language_mode="en",
        timeout_s=10.0,
    )
    payloads: list[dict] = []
    timeouts: list[float] = []
    closed = {"flag": False}
    now_vals = iter([100.0, 102.0])

    class _TrackedHTTPError(urllib.error.HTTPError):
        def close(self):
            closed["flag"] = True

    def fake_urlopen(req, timeout):
        payloads.append(json.loads(req.data.decode("utf-8")))
        timeouts.append(timeout)
        if len(payloads) == 1:
            raise _TrackedHTTPError(
                req.full_url,
                status_code,
                "Bad Request",
                {},
                io.BytesIO(b'{"message":"invalid asr_options"}'),  # type: ignore[arg-type]
            )
        return _FakeHTTPResponse(
            json.dumps({"text": "hello native"}).encode("utf-8")
        )

    with (
        patch(
            "daobidao.stt.cloud.time.monotonic",
            side_effect=lambda: next(now_vals),
        ),
        patch("urllib.request.urlopen", side_effect=fake_urlopen),
    ):
        assert stt.transcribe(wav) == "hello native"

    assert closed["flag"] is True
    assert len(payloads) == 2
    assert payloads[0]["parameters"]["asr_options"] == {"language": "en"}
    assert "asr_options" not in payloads[1]["parameters"]
    assert timeouts[0] == pytest.approx(10.0)
    assert timeouts[1] == pytest.approx(8.0)


def test_dashscope_native_does_not_retry_when_budget_exhausted():
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        model="qwen-audio-4-asr",
        language_mode="en",
        timeout_s=10.0,
    )
    calls = 0
    closed = {"flag": False}
    now_vals = iter([100.0, 109.96])

    class _TrackedHTTPError(urllib.error.HTTPError):
        def close(self):
            closed["flag"] = True

    def fake_urlopen(req, timeout):
        nonlocal calls
        calls += 1
        raise _TrackedHTTPError(
            req.full_url,
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"message":"invalid asr_options"}'),  # type: ignore[arg-type]
        )

    with (
        patch(
            "daobidao.stt.cloud.time.monotonic",
            side_effect=lambda: next(now_vals),
        ),
        patch("urllib.request.urlopen", side_effect=fake_urlopen),
        pytest.raises(CloudHTTPError) as exc_info,
    ):
        stt.transcribe(wav)

    assert calls == 1
    assert closed["flag"] is True
    assert exc_info.value.status_code == 400
    assert "invalid asr_options" in str(exc_info.value)


# --- CloudASRSTT flags, configure, and probe ---


def test_cloud_asr_flags_short_audio_and_configure():
    stt = CloudASRSTT(api_key="sk-never-log")
    assert stt.supports_streaming is True
    assert stt.engine_name == "cloud"
    assert stt.streaming_chunk_samples == 1600
    assert stt.config.model == "qwen-audio-3.1-asr-flash"

    with patch("daobidao.stt.cloud.logger.info") as mock_log:
        stt.load()
    mock_log.assert_called_once()
    assert "sk-never-log" not in repr(mock_log.call_args)

    with patch("urllib.request.urlopen") as mock_open:
        assert stt.transcribe(b"") == ""
        assert stt.transcribe(_make_wav(0.05)) == ""
        mock_open.assert_not_called()

    stt.configure(model="qwen-audio-4-asr", hotwords=["Rust"])
    assert stt.config.model == "qwen-audio-4-asr"
    assert stt.config.hotwords == ["Rust"]
    assert stt.config.api_key == "sk-never-log"


def test_probe_cloud_connection_offline_and_streaming():
    ok, msg = probe_cloud_connection(CloudASRConfig(base_url=""))
    assert ok is False
    assert "required" in msg

    cfg = CloudASRConfig(model="qwen-audio-4-asr", api_key="sk-s")
    with patch(
        "urllib.request.urlopen",
        return_value=_FakeHTTPResponse(
            json.dumps({"text": "你好"}, ensure_ascii=False).encode("utf-8")
        ),
    ):
        ok, msg = probe_cloud_connection(cfg, streaming=False)
    assert ok is True
    assert msg == "你好"

    with patch(
        "daobidao.stt.cloud.probe_cloud_streaming",
        return_value=(
            True,
            "qwen-audio-4-asr-streaming (dashscope_ws_inference)",
        ),
    ) as mock_probe_ws:
        ok, msg = probe_cloud_connection(cfg, streaming=True)
    assert ok is True
    assert "qwen-audio-4-asr-streaming" in msg
    mock_probe_ws.assert_called_once()
    assert mock_probe_ws.call_args.kwargs["model"] == (
        "qwen-audio-4-asr-streaming"
    )
    assert mock_probe_ws.call_args.kwargs["ws_url"] == (
        "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
    )

    bad_cfg = CloudASRConfig(base_url="not-a-url")
    ok, msg = probe_cloud_connection(bad_cfg, streaming=True)
    assert ok is False
    assert "valid" in msg
