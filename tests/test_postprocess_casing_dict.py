"""Tests for online auto-updating casing dictionary (mocked network)."""

from __future__ import annotations

import json
import time
import urllib.error
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from daobidao.postprocess import (
    CasingDictManager,
    PostProcessConfig,
    TextPostProcessor,
    extract_hotword_casing,
    filter_safe_online_terms,
)
from daobidao.postprocess.casing_dict import (
    fetch_online_casing_terms,
    parse_autocorrect_yaml,
    parse_case_police_json,
)


class _FakeHTTPResponse(BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _wait_sync_done(mgr: CasingDictManager, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = mgr.snapshot()
        if not snap["updating"]:
            return snap
        time.sleep(0.01)
    return mgr.snapshot()


def test_parse_autocorrect_yaml_plain_and_aliases() -> None:
    sample = (
        "spellcheck:\n"
        "  words:\n"
        "    - ActiveMQ\n"
        "    - AppStore = App Store\n"
        "    - NodeJS = Node.js\n"
        "    - 123\n"
    )
    parsed = parse_autocorrect_yaml(sample)
    assert parsed["activemq"] == "ActiveMQ"
    assert parsed["appstore"] == "App Store"
    assert parsed["app store"] == "App Store"
    assert parsed["nodejs"] == "Node.js"
    assert parsed["node.js"] == "Node.js"

    assert parse_autocorrect_yaml(":::bad yaml[[[") == {}
    assert parse_autocorrect_yaml("[]") == {}
    assert parse_autocorrect_yaml("spellcheck: []") == {}
    assert parse_autocorrect_yaml("spellcheck:\n  words: bad") == {}


def test_parse_case_police_json() -> None:
    parsed = parse_case_police_json(
        json.dumps({"ClickHouse": "ClickHouse", "vim": "Vim", "bad": 123})
    )
    assert parsed == {"clickhouse": "ClickHouse", "vim": "Vim"}
    assert parse_case_police_json("{not json") == {}
    assert parse_case_police_json("[1, 2, 3]") == {}


def test_filter_safe_online_terms() -> None:
    raw = {
        "go": "Go",
        "it": "IT",
        "less": "Less",
        "dos": "DOS",
        "ont": "ONT",
        "nvdia": "NVDIA",
        "ai": "AI",
        "123": "123",
        "bad\nkey": "BadKey",
        "goodkey": "Good\tVal",
        "clickhouse": "ClickHouse",
        "airdrop": "AirDrop",
        "cuda": "CUDA",
        "node.js": "Node.js",
        "objective-c": "Objective-C",
        "中文": "中文",
    }
    filtered = filter_safe_online_terms(raw)
    assert filtered == {
        "clickhouse": "ClickHouse",
        "airdrop": "AirDrop",
        "cuda": "CUDA",
        "node.js": "Node.js",
        "objective-c": "Objective-C",
    }


def test_extract_hotword_casing() -> None:
    hotwords = [
        "Qwen3",
        "vLLM",
        "daobidao",
        "LangGraph",
        "纯中文热词",
        "a",
        "is",
        "in",
        "AI",
        "123",
        "bad\nword",
    ]
    extracted = extract_hotword_casing(hotwords)
    assert extracted == {
        "qwen3": "Qwen3",
        "vllm": "vLLM",
        "daobidao": "daobidao",
        "langgraph": "LangGraph",
        "ai": "AI",
    }


def test_fetch_online_casing_terms_fallback_and_precedence() -> None:
    ac_yaml = "spellcheck:\n  words:\n    - ActiveMQ\n    - VIM\n    - NVDIA\n"
    softwares_json = json.dumps({"vim": "Vim", "clickhouse": "ClickHouse"})

    def fake_urlopen(req, timeout):
        url = req.full_url
        if "cdn.jsdelivr.net" in url and "autocorrect" in url:
            raise urllib.error.URLError("cdn blocked")
        if "raw.githubusercontent.com" in url and "autocorrect" in url:
            return _FakeHTTPResponse(ac_yaml.encode("utf-8"))
        if url.endswith("softwares.json"):
            return _FakeHTTPResponse(softwares_json.encode("utf-8"))
        raise urllib.error.URLError("partial failure")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        terms, sources = fetch_online_casing_terms(timeout=1.0)

    assert terms["activemq"] == "ActiveMQ"
    assert terms["clickhouse"] == "ClickHouse"
    # case-police overrides autocorrect on vim -> Vim
    assert terms["vim"] == "Vim"
    assert "nvdia" not in terms
    assert sources == ["autocorrect", "case-police:softwares.json"]

    with patch(
        "urllib.request.urlopen", side_effect=urllib.error.URLError("offline")
    ):
        terms, sources = fetch_online_casing_terms(timeout=1.0)
    assert terms == {}
    assert sources == []


def test_manager_cache_ttl_priority_and_corrupt_recovery(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "casing_dict.json"
    calls = [0]

    def fake_fetch():
        calls[0] += 1
        return (
            {
                "clickhouse": "ClickHouse",
                "github": "github-wrong",  # builtin must win
                "customlib": "CustomLib",
            },
            ["mock"],
        )

    mgr = CasingDictManager(
        cache_path=cache_path, ttl_seconds=60.0, fetcher=fake_fetch
    )
    assert mgr.is_stale() is True
    assert mgr.trigger_if_stale() is True
    snap = _wait_sync_done(mgr)
    assert snap["online_count"] == 3
    assert snap["sources"] == ["mock"]
    assert snap["error"] is None
    assert calls[0] == 1
    assert cache_path.is_file()

    # Fresh cache skips trigger_if_stale
    assert mgr.is_stale() is False
    assert mgr.trigger_if_stale() is False
    assert calls[0] == 1

    # Priority: online < builtin < hotwords
    merged = mgr.build_casing_map(
        {"github": "GitHub", "python": "Python"},
        hotwords=["CustomLibOverride", "customlib"],
    )
    assert merged["github"] == "GitHub"
    assert merged["clickhouse"] == "ClickHouse"
    assert merged["customlib"] == "customlib"
    assert merged["customliboverride"] == "CustomLibOverride"

    # Reload from disk cache without hitting fetcher
    reloaded = CasingDictManager(
        cache_path=cache_path, ttl_seconds=60.0, fetcher=fake_fetch
    )
    assert reloaded.is_stale() is False
    assert reloaded.snapshot()["online_count"] == 3
    assert calls[0] == 1

    # Expired TTL marks stale and refetches
    expired = CasingDictManager(
        cache_path=cache_path, ttl_seconds=-1.0, fetcher=fake_fetch
    )
    assert expired.is_stale() is True
    assert expired.trigger_if_stale() is True
    _wait_sync_done(expired)
    assert calls[0] == 2

    # Corrupted cache falls back cleanly to empty online terms
    bad_cache = tmp_path / "bad.json"
    bad_cache.write_text("{corrupt", encoding="utf-8")
    corrupt_mgr = CasingDictManager(cache_path=bad_cache, fetcher=fake_fetch)
    assert corrupt_mgr.snapshot()["online_count"] == 0
    assert corrupt_mgr.is_stale() is True


def test_manager_preserves_existing_terms_on_empty_fetch(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "casing.json"
    state = {"ok": True}

    def flaky_fetch():
        if state["ok"]:
            return {"clickhouse": "ClickHouse"}, ["mock"]
        return {}, []

    mgr = CasingDictManager(cache_path=cache_path, fetcher=flaky_fetch)
    mgr.trigger_async()
    _wait_sync_done(mgr)
    assert mgr.snapshot()["online_count"] == 1

    state["ok"] = False
    mgr.trigger_async()
    snap = _wait_sync_done(mgr)
    assert snap["online_count"] == 1
    assert snap["error"] is not None


def test_pipeline_hot_reloads_online_dict_and_respects_toggle(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "casing.json"
    mgr = CasingDictManager(
        cache_path=cache_path,
        fetcher=lambda: ({"clickhouse": "ClickHouse"}, ["mock"]),
    )
    pp = TextPostProcessor(
        PostProcessConfig(hotwords=["MyProj", "daobidao"]),
        casing_manager=mgr,
    )
    # Before sync: builtin + hotwords work, online term untouched
    assert (
        pp.process("我在myproj用clickhouse和github")
        == "我在 MyProj 用 clickhouse 和 GitHub"
    )

    # After sync: cached regex rebuilds automatically on version bump
    mgr.trigger_async()
    _wait_sync_done(mgr)
    assert (
        pp.process("我在myproj用clickhouse和github")
        == "我在 MyProj 用 ClickHouse 和 GitHub"
    )

    # Disabling online_casing_dict isolates pipeline from online terms
    pp_offline = TextPostProcessor(
        PostProcessConfig(online_casing_dict=False, hotwords=["MyProj"]),
        casing_manager=mgr,
    )
    assert (
        pp_offline.process("我在myproj用clickhouse和github")
        == "我在 MyProj 用 clickhouse 和 GitHub"
    )


def test_get_casing_cache_path_env_branches(monkeypatch) -> None:
    from daobidao.postprocess import casing_dict

    monkeypatch.setattr(casing_dict, "IS_MACOS", True)
    monkeypatch.setattr(
        casing_dict.os.path,
        "expanduser",
        lambda p: "/Users/test/Library/Caches/Daobidao",
    )
    assert casing_dict.get_casing_cache_path() == Path(
        "/Users/test/Library/Caches/Daobidao/casing_dict.json"
    )

    monkeypatch.setattr(casing_dict, "IS_MACOS", False)
    monkeypatch.setenv("XDG_CACHE_HOME", "/tmp/custom-cache")
    assert casing_dict.get_casing_cache_path() == Path(
        "/tmp/custom-cache/daobidao/casing_dict.json"
    )

    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(
        casing_dict.os.path, "expanduser", lambda p: "/home/test/.cache"
    )
    assert casing_dict.get_casing_cache_path() == Path(
        "/home/test/.cache/daobidao/casing_dict.json"
    )


def test_download_text_handles_http_exception_and_partial_sync_preserves_cache(
    tmp_path: Path,
) -> None:
    import http.client

    from daobidao.postprocess.casing_dict import _download_text

    calls = [0]

    def fake_urlopen(req, timeout):
        calls[0] += 1
        if calls[0] == 1:
            raise http.client.IncompleteRead(b"partial")
        return _FakeHTTPResponse(b'{"clickhouse": "ClickHouse"}')

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert _download_text(["https://a", "https://b"], timeout=1.0) == (
            '{"clickhouse": "ClickHouse"}'
        )

    cache_path = tmp_path / "casing.json"
    state = {"full": True}

    def partial_fetch():
        if state["full"]:
            return {"clickhouse": "ClickHouse", "airdrop": "AirDrop"}, [
                "autocorrect",
                "case-police:softwares.json",
            ]
        return {"clickhouse": "ClickHouse"}, ["autocorrect"]

    mgr = CasingDictManager(cache_path=cache_path, fetcher=partial_fetch)
    mgr.trigger_async()
    _wait_sync_done(mgr)
    assert mgr.snapshot()["online_count"] == 2

    state["full"] = False
    mgr.trigger_async()
    snap = _wait_sync_done(mgr)
    assert snap["online_count"] == 2
    assert snap["error"] is not None

    bad_mgr = CasingDictManager(
        cache_path=tmp_path / "bad.json",
        fetcher=lambda: ("not-a-mapping", ["mock"]),  # type: ignore[return-value]
    )
    bad_mgr.trigger_async()
    bad_snap = _wait_sync_done(bad_mgr)
    assert bad_snap["updating"] is False
    assert bad_snap["error"] is not None
