"""Tests for formatter, replacements, and streaming delta pipeline."""

from __future__ import annotations

import pytest

from daobidao.postprocess import (
    PostProcessConfig,
    TextPostProcessor,
    apply_replacements,
    clean_mixed_punctuation,
    ends_with_replacement_prefix,
    format_cjk_latin_spacing,
    format_replacements_text,
    normalize_english_casing,
    normalize_hotwords_list,
    parse_replacements_text,
    remove_oral_fillers,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("我在用macos和github", "我在用macOS和GitHub"),
        ("写typescript和pytorch", "写TypeScript和PyTorch"),
        ("调用api和llm", "调用API和LLM"),
        ("it is going to pm am", "it is going to pm am"),
        ("go home", "go home"),
        ("node.js和next.js", "Node.js和Next.js"),
        ("https://example.com/api/v1", "https://example.com/api/v1"),
        ("", ""),
    ],
)
def test_normalize_english_casing(raw: str, expected: str) -> None:
    assert normalize_english_casing(raw) == expected


@pytest.mark.parametrize(
    "raw,prev_char,expected",
    [
        ("使用Python写代码", "", "使用 Python 写代码"),
        ("2026年5月8号", "", "2026年5月8号"),
        ("预算50万", "", "预算 50万"),
        ("第12轮测试", "", "第12轮测试"),
        ("共100块", "", "共100块"),
        ("延迟123毫秒", "", "延迟 123毫秒"),
        ("版本3.12", "", "版本3.12"),
        ("Python", "使用", " Python"),
        ("代码", "Python", " 代码"),
        ("123", "测试", " 123"),
        ("年", "2026", "年"),
        ("万", "50", "万"),
        ("12", "第", "12"),
        ("", "中", ""),
    ],
)
def test_format_cjk_latin_spacing(
    raw: str, prev_char: str, expected: str
) -> None:
    assert format_cjk_latin_spacing(raw, prev_char=prev_char) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("你好 ， world 。", "你好，world。"),
        ("益州疲 ，front right。", "益州疲，front right。"),
        ("hello，world。", "Hello, world."),
        ("hello。world", "Hello. World"),
        ("macOS is great。", "macOS is great."),
        ("https://example.com/api/v1", "https://example.com/api/v1"),
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434"),
        ("open config.yaml at 12:30 pm", "open config.yaml at 12:30 pm"),
        ("use Node.js and Next.js", "use Node.js and Next.js"),
        ("测试，，，完毕。。", "测试，完毕。"),
        ("wait... really", "wait... really"),
        ("", ""),
    ],
)
def test_clean_mixed_punctuation(raw: str, expected: str) -> None:
    assert clean_mixed_punctuation(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("嗯，今天天气不错", "今天天气不错"),
        ("那个，我们来讨论一下", "我们来讨论一下"),
        ("我我我想去吃饭", "我想去吃饭"),
        ("这这这个方案不错", "这个方案不错"),
        ("啊啊啊太好了", "啊太好了"),
        # Valid reduplications MUST be preserved
        ("慢慢走，好好看，谢谢", "慢慢走，好好看，谢谢"),
        ("天天开心，刚刚好", "天天开心，刚刚好"),
        ("", ""),
    ],
)
def test_remove_oral_fillers(raw: str, expected: str) -> None:
    assert remove_oral_fillers(raw) == expected


def test_replacements_longest_first_and_word_boundary() -> None:
    rules = {
        "js": "JavaScript",
        "next js": "Next.js",
        "苦不乐他死": "Kubernetes",
    }
    assert (
        apply_replacements("用next js和js写json并部署苦不乐他死", rules)
        == "用Next.js和JavaScript写json并部署Kubernetes"
    )
    assert apply_replacements("", rules) == ""
    assert apply_replacements("hello", {}) == "hello"
    assert apply_replacements("hello", {"  ": "x"}) == "hello"


def test_parse_and_format_replacements_roundtrip() -> None:
    raw = (
        "# comment line\n"
        "\n"
        "苦不乐他死 => Kubernetes\n"
        "foo -> bar\n"
        "baz = qux\n"
        "no separator here\n"
    )
    rules = parse_replacements_text(raw)
    assert rules == {
        "苦不乐他死": "Kubernetes",
        "foo": "bar",
        "baz": "qux",
    }
    formatted = format_replacements_text(rules)
    assert parse_replacements_text(formatted) == rules
    assert format_replacements_text({}) == ""
    assert parse_replacements_text("") == {}


def test_ends_with_replacement_prefix() -> None:
    rules = {"Kubernetes": "K8s", "苦不乐他死": "Kubernetes"}
    assert ends_with_replacement_prefix("今天部署苦不", rules) is True
    assert ends_with_replacement_prefix("try kube", rules) is True
    assert ends_with_replacement_prefix("今天部署", rules) is False
    assert ends_with_replacement_prefix("", rules) is False
    assert ends_with_replacement_prefix("abc", {}) is False


def test_normalize_hotwords_list() -> None:
    assert normalize_hotwords_list(
        "Kubernetes, TypeScript\nkubernetes， API"
    ) == [
        "Kubernetes",
        "TypeScript",
        "API",
    ]
    assert normalize_hotwords_list(["a, b", "B\nc"]) == ["a", "b", "c"]
    assert normalize_hotwords_list(None) == []


def test_pipeline_offline_and_streaming_deltas() -> None:
    pp = TextPostProcessor.from_app_config(
        {
            "qwen3": {"hotwords": ["Kubernetes"]},
            "postprocess": {
                "itn_enabled": True,
                "cjk_latin_spacing": True,
                "english_casing": True,
                "remove_fillers": True,
                "replacements": {"苦不乐他死": "Kubernetes"},
            },
        }
    )
    out = pp.process("嗯，我用macos部署苦不乐他死版本三点一二点五")
    assert out == "我用 macOS 部署 Kubernetes 版本3.12.5"

    # Streaming deltas preserve boundary spacing without modifying prior output
    emitted = ""
    deltas = []
    for raw, is_final in [
        ("我在用", False),
        ("macos部署", False),
        ("一二三", True),
    ]:
        d = pp.process_stream_delta(emitted, raw, is_final=is_final)
        deltas.append(d)
        emitted += d
    assert emitted == "我在用 macOS 部署 123"
    assert "".join(deltas) == emitted
    assert pp.process_stream_delta("abc", "", is_final=False) == ""
    assert pp.process("") == ""

    # Disabled toggles leave input untouched
    noop_pp = TextPostProcessor(
        PostProcessConfig(
            itn_enabled=False,
            cjk_latin_spacing=False,
            english_casing=False,
            remove_fillers=False,
        )
    )
    assert noop_pp.process("嗯，我用macos一二三") == "嗯，我用macos一二三"
    assert (
        TextPostProcessor().process("use nodejs and nextjs")
        == "use Node.js and Next.js"
    )
