"""Tests for optional LLM polish client (mocked urllib, no network)."""

from __future__ import annotations

import json
import urllib.error
from io import BytesIO
from unittest.mock import patch

import pytest

from daobidao.postprocess.llm_polish import (
    LLMPolishConfig,
    _build_thinking_params,
    _strip_thinking_tags,
    polish_text,
    probe_llm_connection,
)


class _FakeHTTPResponse(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _make_resp(content: str) -> _FakeHTTPResponse:
    body = json.dumps(
        {"choices": [{"message": {"content": content}}]},
        ensure_ascii=False,
    ).encode("utf-8")
    return _FakeHTTPResponse(body)


def test_polish_disabled_is_noop():
    cfg = LLMPolishConfig(enabled=False)
    with patch("urllib.request.urlopen") as mock_open:
        assert polish_text("测试一二三", cfg) == "测试一二三"
        mock_open.assert_not_called()


def test_polish_success_and_hotwords_and_auth():
    cfg = LLMPolishConfig(
        enabled=True,
        base_url="http://127.0.0.1:11434/v1/",
        api_key="sk-test",
        model="qwen2.5:3b",
        timeout_s=2.0,
    )
    captured = {}

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _make_resp('"测试 123"')

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        out = polish_text(
            "测试一二三", cfg, hotwords=["Kubernetes", "daobidao"]
        )

    assert out == "测试 123"
    assert captured["url"] == "http://127.0.0.1:11434/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["timeout"] == 2.0
    sys_msg = captured["payload"]["messages"][0]["content"]
    assert "Kubernetes, daobidao" in sys_msg


def test_polish_network_error_falls_back():
    cfg = LLMPolishConfig(enabled=True)
    with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
        assert polish_text("原文", cfg) == "原文"


def test_polish_empty_output_falls_back():
    cfg = LLMPolishConfig(enabled=True)
    with patch("urllib.request.urlopen", return_value=_make_resp("   ")):
        assert polish_text("原文", cfg) == "原文"


def test_polish_length_explosion_guard_falls_back():
    cfg = LLMPolishConfig(enabled=True)
    with patch("urllib.request.urlopen", return_value=_make_resp("长" * 200)):
        assert polish_text("你好", cfg) == "你好"


def test_llm_config_from_dict_bad_timeout():
    cfg = LLMPolishConfig.from_dict({"enabled": True, "timeout_s": "oops"})
    assert cfg.timeout_s == 4.0
    cfg_low = LLMPolishConfig.from_dict({"timeout_s": 0.1})
    assert cfg_low.timeout_s == 0.5


def test_llm_connection_success_and_failures():
    cfg = LLMPolishConfig(enabled=False, base_url="http://localhost:11434/v1")
    with patch("urllib.request.urlopen", return_value=_make_resp("测试 123")):
        ok, msg = probe_llm_connection(cfg)
    assert ok is True
    assert msg == "测试 123"

    http_err = urllib.error.HTTPError(
        "http://localhost",
        401,
        "Unauthorized",
        {},
        None,  # type: ignore[arg-type]
    )
    with patch("urllib.request.urlopen", side_effect=http_err):
        ok, msg = probe_llm_connection(cfg)
    assert ok is False
    assert "401" in msg

    with patch("urllib.request.urlopen", return_value=_make_resp("")):
        ok, msg = probe_llm_connection(cfg)
    assert ok is False
    assert "empty" in msg

    ok, msg = probe_llm_connection(LLMPolishConfig(base_url="", model=""))
    assert ok is False


def test_default_model_and_disable_thinking():
    cfg = LLMPolishConfig()
    assert cfg.model == "qwen3.5:4b"
    assert cfg.disable_thinking is True
    parsed = LLMPolishConfig.from_dict({})
    assert parsed.model == "qwen3.5:4b"
    assert parsed.disable_thinking is True


@pytest.mark.parametrize(
    "base_url,model,disable,expected",
    [
        (
            "http://127.0.0.1:11434/v1",
            "qwen3.5:4b",
            True,
            {"reasoning_effort": "none"},
        ),
        (
            "http://localhost:8080/v1",
            "qwen3-4b",
            True,
            {
                "reasoning_effort": "none",
                "chat_template_kwargs": {"enable_thinking": False},
            },
        ),
        (
            "http://127.0.0.1:8000/v1",
            "llama3.2",
            True,
            {"reasoning_effort": "none"},
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "qwen3-8b",
            True,
            {"enable_thinking": False},
        ),
        (
            "https://ark.cn-beijing.volces.com/api/v3",
            "doubao-seed-1-6",
            True,
            {"thinking": {"type": "disabled"}},
        ),
        (
            "https://open.bigmodel.cn/api/paas/v4",
            "glm-4.7",
            True,
            {"thinking": {"type": "disabled"}},
        ),
        (
            "https://api.example.com/v1",
            "deepseek-r1",
            True,
            {"reasoning_effort": "none"},
        ),
        (
            "https://api.example.com/v1",
            "o3-mini",
            True,
            {"reasoning_effort": "none"},
        ),
        (
            "https://api.openai.com/v1",
            "gpt-4.1-nano",
            True,
            {},
        ),
        (
            "https://api.openai.com/v1",
            "deepseek-chat",
            True,
            {},
        ),
        (
            "http://127.0.0.1:11434/v1",
            "qwen3.5:4b",
            False,
            {},
        ),
    ],
)
def test_build_thinking_params_by_provider(
    base_url: str,
    model: str,
    disable: bool,
    expected: dict,
) -> None:
    cfg = LLMPolishConfig(
        base_url=base_url,
        model=model,
        disable_thinking=disable,
    )
    assert _build_thinking_params(cfg) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("<think>reasoning...</think>最终答案", "最终答案"),
        ("<THINK>a\nb</THINK>\n你好 123", "你好 123"),
        ("prefill reasoning</think>清理后文本", "清理后文本"),
        ("结果<think>truncated tail", "结果"),
        ("无标签文本", "无标签文本"),
        ("", ""),
    ],
)
def test_strip_thinking_tags(raw: str, expected: str) -> None:
    assert _strip_thinking_tags(raw) == expected


def test_polish_and_probe_strip_thinking_tags() -> None:
    cfg = LLMPolishConfig(enabled=True, model="qwen3.5:4b")
    with patch(
        "urllib.request.urlopen",
        side_effect=lambda *a, **kw: _make_resp(
            "<think>分析一下</think>测试 123"
        ),
    ):
        assert polish_text("测试一二三", cfg) == "测试 123"
        ok, msg = probe_llm_connection(cfg)
        assert ok is True
        assert msg == "测试 123"


@pytest.mark.parametrize("status_code", [400, 422])
def test_polish_retries_without_thinking_params_on_400_422(
    status_code: int,
) -> None:
    cfg = LLMPolishConfig(
        enabled=True,
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
    )
    payloads: list[dict] = []

    def fake_urlopen(req, timeout):
        payload = json.loads(req.data.decode("utf-8"))
        payloads.append(payload)
        if len(payloads) == 1:
            raise urllib.error.HTTPError(
                req.full_url,
                status_code,
                "Bad Request",
                {},
                None,  # type: ignore[arg-type]
            )
        return _make_resp("测试 123")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert polish_text("测试一二三", cfg) == "测试 123"

    assert len(payloads) == 2
    assert payloads[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in payloads[1]


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_polish_rejects_truncated_or_filtered_finish_reason(
    reason: str,
) -> None:
    cfg = LLMPolishConfig(enabled=True, model="qwen3.5:4b")
    raw = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": reason,
                    "message": {"content": "截断文本<think>思考"},
                }
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")
    with patch(
        "urllib.request.urlopen",
        side_effect=lambda *a, **kw: _FakeHTTPResponse(raw),
    ):
        assert polish_text("原始完整文本", cfg) == "原始完整文本"
        ok, msg = probe_llm_connection(cfg)
        assert ok is False
        assert reason in msg


def test_polish_retry_respects_total_timeout_budget_and_closes_http_error():
    cfg = LLMPolishConfig(
        enabled=True,
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3.5:4b",
        timeout_s=4.0,
    )
    timeouts: list[float] = []
    closed = {"flag": False}
    now_vals = iter([100.0, 103.2])

    class _TrackedHTTPError(urllib.error.HTTPError):
        def close(self):
            closed["flag"] = True

    def fake_urlopen(req, timeout):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            raise _TrackedHTTPError(
                req.full_url,
                400,
                "Bad Request",
                {},
                None,  # type: ignore[arg-type]
            )
        return _make_resp("测试 123")

    with (
        patch(
            "daobidao.postprocess.llm_polish.time.monotonic",
            side_effect=lambda: next(now_vals),
        ),
        patch("urllib.request.urlopen", side_effect=fake_urlopen),
    ):
        assert polish_text("测试一二三", cfg) == "测试 123"

    assert closed["flag"] is True
    assert len(timeouts) == 2
    assert timeouts[0] == pytest.approx(4.0)
    assert timeouts[1] == pytest.approx(0.8)


def test_llm_config_from_dict_handles_none_and_clamps_timeout():
    cfg = LLMPolishConfig.from_dict(
        {
            "base_url": None,
            "api_key": None,
            "model": None,
            "timeout_s": None,
        }
    )
    assert cfg.base_url == "http://127.0.0.1:11434/v1"
    assert cfg.api_key == ""
    assert cfg.model == "qwen3.5:4b"
    assert cfg.timeout_s == 4.0

    assert LLMPolishConfig.from_dict({"timeout_s": 999}).timeout_s == 30.0
    assert (
        LLMPolishConfig.from_dict({"timeout_s": float("inf")}).timeout_s == 4.0
    )
