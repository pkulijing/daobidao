"""Tests for cloud ASR backend (mocked urllib, no network)."""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import wave
from unittest.mock import patch

import pytest

from daobidao.stt.cloud import (
    DEFAULT_CLOUD_BASE_URL,
    DEFAULT_CLOUD_MODEL,
    DEFAULT_CLOUD_TIMEOUT_S,
    CloudASRConfig,
    CloudASRSTT,
    CloudHTTPError,
    _resolve_api_style_and_url,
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


def _make_chat_resp(content) -> _FakeHTTPResponse:
    body = json.dumps(
        {"choices": [{"message": {"content": content}}]},
        ensure_ascii=False,
    ).encode("utf-8")
    return _FakeHTTPResponse(body)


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


# --- CloudASRConfig ---


def test_config_defaults_and_none_handling():
    cfg = CloudASRConfig.from_dict(None)
    assert cfg.base_url == DEFAULT_CLOUD_BASE_URL
    assert cfg.api_key == ""
    assert cfg.model == DEFAULT_CLOUD_MODEL
    assert cfg.timeout_s == DEFAULT_CLOUD_TIMEOUT_S
    assert cfg.api_style == "auto"
    assert cfg.language_mode == "mixed"
    assert cfg.hotwords == []

    cfg2 = CloudASRConfig.from_dict(
        {
            "base_url": None,
            "api_key": None,
            "model": None,
            "timeout_s": None,
            "api_style": None,
            "language_mode": None,
            "hotwords": "PyTorch, Kubernetes\npytorch, daobidao",
        }
    )
    assert cfg2.base_url == DEFAULT_CLOUD_BASE_URL
    assert cfg2.api_key == ""
    assert cfg2.model == DEFAULT_CLOUD_MODEL
    assert cfg2.timeout_s == DEFAULT_CLOUD_TIMEOUT_S
    assert cfg2.api_style == "auto"
    assert cfg2.language_mode == "mixed"
    assert cfg2.hotwords == ["PyTorch", "Kubernetes", "daobidao"]


def test_config_clamps_timeout_and_sanitizes_enums():
    assert CloudASRConfig.from_dict({"timeout_s": "oops"}).timeout_s == 15.0
    assert CloudASRConfig.from_dict({"timeout_s": float("nan")}).timeout_s == (
        15.0
    )
    assert CloudASRConfig.from_dict({"timeout_s": float("inf")}).timeout_s == (
        15.0
    )
    assert CloudASRConfig.from_dict({"timeout_s": 0.1}).timeout_s == 1.0
    assert CloudASRConfig.from_dict({"timeout_s": 999}).timeout_s == 120.0
    cfg = CloudASRConfig.from_dict(
        {"api_style": "bogus", "language_mode": "fr"}
    )
    assert cfg.api_style == "auto"
    assert cfg.language_mode == "mixed"


# --- Endpoint resolution ---


@pytest.mark.parametrize(
    "base_url,model,api_style,expected_style,expected_url",
    [
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "qwen3-asr-flash",
            "auto",
            "chat_completions",
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        ),
        (
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/",
            "custom-asr",
            "auto",
            "chat_completions",
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions",
        ),
        (
            "https://ws123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "my-model",
            "auto",
            "chat_completions",
            "https://ws123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
        ),
        (
            "https://proxy-dashscope.aliyuncs.com/v1",
            "whisper-large-v3-turbo",
            "auto",
            "audio_transcriptions",
            "https://proxy-dashscope.aliyuncs.com/v1/audio/transcriptions",
        ),
        (
            "https://proxy.example.com/v1",
            "qwen3-asr-flash",
            "auto",
            "chat_completions",
            "https://proxy.example.com/v1/chat/completions",
        ),
        (
            "https://api.openai.com/v1",
            "gpt-4o-transcribe",
            "auto",
            "audio_transcriptions",
            "https://api.openai.com/v1/audio/transcriptions",
        ),
        (
            "https://api.groq.com/openai/v1",
            "whisper-large-v3-turbo",
            "auto",
            "audio_transcriptions",
            "https://api.groq.com/openai/v1/audio/transcriptions",
        ),
        (
            "https://api.siliconflow.cn/v1",
            "FunAudioLLM/SenseVoiceSmall",
            "auto",
            "audio_transcriptions",
            "https://api.siliconflow.cn/v1/audio/transcriptions",
        ),
        (
            "https://custom.example.com/v1/chat/completions",
            "whisper-1",
            "auto",
            "chat_completions",
            "https://custom.example.com/v1/chat/completions",
        ),
        (
            "https://custom.example.com/v1/audio/transcriptions",
            "qwen3-asr-flash",
            "auto",
            "audio_transcriptions",
            "https://custom.example.com/v1/audio/transcriptions",
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "qwen3-asr-flash",
            "audio_transcriptions",
            "audio_transcriptions",
            "https://dashscope.aliyuncs.com/compatible-mode/v1/audio/transcriptions",
        ),
        (
            "https://api.example.com/v1",
            "custom-model",
            "chat_completions",
            "chat_completions",
            "https://api.example.com/v1/chat/completions",
        ),
        (
            "https://ws123.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "qwen-audio-4-asr",
            "auto",
            "dashscope_native",
            "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "qwen-audio-3.1-asr-flash",
            "auto",
            "dashscope_native",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://dashscope.aliyuncs.com/api/v1",
            "qwen3-asr-flash",
            "auto",
            "dashscope_native",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://custom.example.com/api/v1/services/aigc/multimodal-generation/generation",
            "any-model",
            "auto",
            "dashscope_native",
            "https://custom.example.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://dashscope.aliyuncs.com",
            "qwen3-asr-flash",
            "dashscope_native",
            "dashscope_native",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://dashscope.aliyuncs.com/api/v1",
            "qwen3-asr-flash",
            "dashscope_native",
            "dashscope_native",
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://proxy.example.com/bailian/compatible-mode/v1",
            "qwen-audio-4-asr",
            "dashscope_native",
            "dashscope_native",
            "https://proxy.example.com/bailian/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://proxy.example.com/compatible-mode/v1",
            "qwen-audio-4-asr",
            "auto",
            "dashscope_native",
            "https://proxy.example.com/api/v1/services/aigc/multimodal-generation/generation",
        ),
        (
            "https://proxy.example.com/v1",
            "qwen-audio-4-asr",
            "auto",
            "chat_completions",
            "https://proxy.example.com/v1/chat/completions",
        ),
    ],
)
def test_resolve_api_style_and_url(
    base_url: str,
    model: str,
    api_style: str,
    expected_style: str,
    expected_url: str,
):
    cfg = CloudASRConfig(base_url=base_url, model=model, api_style=api_style)
    assert _resolve_api_style_and_url(cfg) == (expected_style, expected_url)


def test_resolve_api_style_requires_base_url_and_model():
    with pytest.raises(ValueError):
        _resolve_api_style_and_url(CloudASRConfig(base_url="", model="m"))
    with pytest.raises(ValueError):
        _resolve_api_style_and_url(
            CloudASRConfig(base_url="https://example.com/v1", model="  ")
        )


# --- DashScope / Qwen chat completions path ---


def test_dashscope_chat_completions_payload_and_response():
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-secret",
        model="qwen3-asr-flash",
        language_mode="zh",
        hotwords=["Kubernetes", "daobidao"],
    )
    captured = {}

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["timeout"] = timeout
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _make_chat_resp("  你好 Kubernetes  ")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        out = stt.transcribe(wav)

    assert out == "你好 Kubernetes"
    assert captured["url"] == (
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    )
    assert captured["auth"] == "Bearer sk-secret"
    assert captured["timeout"] == DEFAULT_CLOUD_TIMEOUT_S
    payload = captured["payload"]
    assert payload["model"] == "qwen3-asr-flash"
    assert payload["stream"] is False
    assert payload["asr_options"] == {"language": "zh"}
    assert payload["messages"][0] == {
        "role": "system",
        "content": [{"type": "text", "text": "Kubernetes, daobidao"}],
    }
    expected_b64 = base64.b64encode(wav).decode("ascii")
    assert payload["messages"][1]["content"][0]["input_audio"]["data"] == (
        f"data:audio/wav;base64,{expected_b64}"
    )


def test_dashscope_mixed_mode_omits_asr_options_and_handles_silence():
    wav = _make_wav(0.3)
    stt = CloudASRSTT(language_mode="mixed")
    captured = {}

    def fake_urlopen(req, timeout):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _make_chat_resp(None)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        out = stt.transcribe(wav)

    assert out == ""
    assert "asr_options" not in captured["payload"]


def test_dashscope_handles_list_content_blocks():
    wav = _make_wav(0.3)
    stt = CloudASRSTT()
    with patch(
        "urllib.request.urlopen",
        return_value=_make_chat_resp([{"text": "Hello "}, {"text": "world"}]),
    ):
        assert stt.transcribe(wav) == "Hello world"


@pytest.mark.parametrize("status_code", [400, 422])
def test_dashscope_retries_without_asr_options_respecting_budget(
    status_code: int,
):
    wav = _make_wav(0.3)
    stt = CloudASRSTT(language_mode="en", timeout_s=10.0)
    payloads: list[dict] = []
    timeouts: list[float] = []
    closed = {"flag": False}
    now_vals = iter([50.0, 52.5])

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
                None,  # type: ignore[arg-type]
            )
        return _make_chat_resp("hello")

    with (
        patch(
            "daobidao.stt.cloud.time.monotonic",
            side_effect=lambda: next(now_vals),
        ),
        patch("urllib.request.urlopen", side_effect=fake_urlopen),
    ):
        assert stt.transcribe(wav) == "hello"

    assert closed["flag"] is True
    assert len(payloads) == 2
    assert payloads[0]["asr_options"] == {"language": "en"}
    assert "asr_options" not in payloads[1]
    assert timeouts[0] == pytest.approx(10.0)
    assert timeouts[1] == pytest.approx(7.5)


def test_generic_chat_audio_payload():
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        base_url="https://api.openai.com/v1",
        api_key="sk-oa",
        model="gpt-4o-audio-preview",
        language_mode="en",
        hotwords=["TypeScript"],
    )
    captured = {}

    def fake_urlopen(req, timeout):
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _make_chat_resp("TypeScript rocks")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert stt.transcribe(wav) == "TypeScript rocks"

    payload = captured["payload"]
    assert payload["temperature"] == 0.0
    assert "asr_options" not in payload
    sys_msg = payload["messages"][0]["content"]
    assert "Primary language: en." in sys_msg
    assert "TypeScript" in sys_msg
    user_parts = payload["messages"][1]["content"]
    assert user_parts[0] == {"type": "text", "text": "Transcribe this audio."}
    assert user_parts[1]["input_audio"] == {
        "data": base64.b64encode(wav).decode("ascii"),
        "format": "wav",
    }


# --- Standard multipart audio/transcriptions path ---


def test_audio_transcriptions_multipart_json_and_plain_text():
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        base_url="https://api.groq.com/openai/v1",
        api_key="gsk-test",
        model="whisper-large-v3-turbo",
        language_mode="zh",
        hotwords=["daobidao", "Kubernetes"],
    )
    captured = {}

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["ct"] = req.get_header("Content-type")
        captured["body"] = req.data
        return _FakeHTTPResponse(
            json.dumps({"text": "  测试文本  "}, ensure_ascii=False).encode(
                "utf-8"
            )
        )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        out = stt.transcribe(wav)

    assert out == "测试文本"
    assert captured["url"] == (
        "https://api.groq.com/openai/v1/audio/transcriptions"
    )
    assert captured["auth"] == "Bearer gsk-test"
    assert captured["ct"].startswith("multipart/form-data; boundary=")
    body = captured["body"]
    assert b'name="model"\r\n\r\nwhisper-large-v3-turbo' in body
    assert b'name="response_format"\r\n\r\njson' in body
    assert b'name="language"\r\n\r\nzh' in body
    assert b'name="prompt"\r\n\r\ndaobidao, Kubernetes' in body
    assert b'filename="audio.wav"' in body
    assert wav in body

    # Plain-text response fallback
    with patch(
        "urllib.request.urlopen",
        return_value=_FakeHTTPResponse(b"  plain text  "),
    ):
        assert stt.transcribe(wav) == "plain text"

    # Valid JSON lacking text/choices MUST raise (not leak raw JSON as text)
    for bad_json in (
        b'{"error": {"message": "quota exceeded"}}',
        b'{"status": "ok"}',
        b"null",
    ):
        with (
            patch(
                "urllib.request.urlopen",
                return_value=_FakeHTTPResponse(bad_json),
            ),
            pytest.raises(ValueError),
        ):
            stt.transcribe(wav)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"choices": ["not-a-dict"]},
        {"choices": [{"message": "not-a-dict"}]},
        {
            "choices": [
                {"message": {"content": "截断"}, "finish_reason": "length"}
            ]
        },
        {
            "choices": [
                {"message": {"content": ""}, "finish_reason": "content_filter"}
            ]
        },
    ],
)
def test_chat_completions_rejects_malformed_or_incomplete_responses(payload):
    wav = _make_wav(0.3)
    stt = CloudASRSTT()
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with (
        patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(raw)),
        pytest.raises(ValueError),
    ):
        stt.transcribe(wav)


# --- CloudASRSTT behavior ---


def test_cloud_asr_flags_short_audio_and_configure():
    stt = CloudASRSTT(api_key="sk-never-log")
    assert stt.supports_streaming is False
    assert stt.engine_name == "cloud"

    with patch("daobidao.stt.cloud.logger.info") as mock_log:
        stt.load()
    mock_log.assert_called_once()
    assert "sk-never-log" not in repr(mock_log.call_args)

    with patch("urllib.request.urlopen") as mock_open:
        assert stt.transcribe(b"") == ""
        assert stt.transcribe(_make_wav(0.05)) == ""
        mock_open.assert_not_called()

    stt.configure(model="whisper-large-v3-turbo", hotwords=["Rust"])
    assert stt.config.model == "whisper-large-v3-turbo"
    assert stt.config.hotwords == ["Rust"]
    assert stt.config.api_key == "sk-never-log"


# --- probe_cloud_connection ---


def test_probe_cloud_connection_cases():
    ok, msg = probe_cloud_connection(CloudASRConfig(base_url="", model=""))
    assert ok is False
    assert "required" in msg

    cfg = CloudASRConfig(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen3-asr-flash",
    )
    with patch(
        "urllib.request.urlopen",
        return_value=_make_chat_resp("你好"),
    ):
        ok, msg = probe_cloud_connection(cfg)
    assert ok is True
    assert msg == "你好"

    with patch(
        "urllib.request.urlopen",
        return_value=_make_chat_resp(""),
    ):
        ok, msg = probe_cloud_connection(cfg)
    assert ok is True
    assert msg == "qwen3-asr-flash (chat_completions)"

    err_json = _make_http_error(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        401,
        "Unauthorized",
        json.dumps({"error": {"message": "invalid api key"}}).encode("utf-8"),
    )
    with patch("urllib.request.urlopen", side_effect=err_json):
        ok, msg = probe_cloud_connection(cfg)
    assert ok is False
    assert "401" in msg
    assert "invalid api key" in msg

    err_plain = _make_http_error(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        400,
        "Bad Request",
        b"bad audio",
    )
    with patch("urllib.request.urlopen", side_effect=err_plain):
        ok, msg = probe_cloud_connection(cfg)
    assert ok is False
    assert "400" in msg
    assert "bad audio" in msg


# --- CloudHTTPError conversion in CloudASRSTT.transcribe ---


def test_transcribe_converts_http_error_to_cloud_http_error_and_closes():
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen3-asr-flash",
    )
    closed = {"flag": False}

    class _TrackedHTTPError(urllib.error.HTTPError):
        def close(self):
            closed["flag"] = True

    body = json.dumps(
        {
            "error": {
                "message": "The dedicated task `asr` does not support this input."
            }
        }
    ).encode("utf-8")
    err = _TrackedHTTPError(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        400,
        "Bad Request",
        {},
        io.BytesIO(body),  # type: ignore[arg-type]
    )

    with (
        patch("urllib.request.urlopen", side_effect=err),
        pytest.raises(CloudHTTPError) as exc_info,
    ):
        stt.transcribe(wav)

    assert isinstance(exc_info.value, RuntimeError)
    assert exc_info.value.status_code == 400
    assert "400" in str(exc_info.value)
    assert "dedicated task" in str(exc_info.value)
    assert closed["flag"] is True


# --- DashScope native multimodal-generation path ---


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
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen-audio-4-asr",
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
        ({"sentence": {"text": ""}}, ""),
        ({"output": {"text": ""}}, ""),
        ({"output": {"sentence": {"text": "   "}}}, ""),
    ],
)
def test_dashscope_native_response_shapes(body, expected):
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen-audio-4-asr",
    )
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(raw)):
        assert stt.transcribe(wav) == expected


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"status": "ok"},
        {"output": "not-a-dict"},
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
        {"sentence": {"text": None}, "text": None},
    ],
)
def test_dashscope_native_rejects_malformed_or_incomplete_responses(body):
    wav = _make_wav(0.3)
    stt = CloudASRSTT(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen-audio-4-asr",
    )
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

    stt = CloudASRSTT(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen-audio-4-asr",
        language_mode="zh",
    )
    calls = 0

    def fake_urlopen(req, timeout):
        nonlocal calls
        calls += 1
        raise _make_http_error(url, 400, "Bad Request", no_words_body)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert stt.transcribe(wav) == ""
    assert calls == 1

    cfg = CloudASRConfig(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen-audio-4-asr",
    )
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

    stt = CloudASRSTT(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen-audio-4-asr",
    )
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

    cfg = CloudASRConfig(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="qwen-audio-4-asr",
    )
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
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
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
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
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
