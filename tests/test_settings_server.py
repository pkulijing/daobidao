"""测试设置页面 Web 服务的 REST API。

针对 src/daobidao/settings_server.py。

启动一个真实的 SettingsServer 在 127.0.0.1 + 一个临时空闲端口上,用
stdlib http.client 打请求验证 handler。所有写操作落在 tmp_path 隔离的
ConfigManager 上,/api/quit 和 /api/restart 走 monkeypatch 后的 no-op
os.kill / os.execv,避免测试进程被真的杀掉。
"""

import http.client
import json
import socket
import time

import pytest

from daobidao import settings_server as ss
from daobidao.config_manager import DEFAULT_CONFIG, ConfigManager


def _free_port() -> int:
    """让 OS 分配一个可用端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def autostart_state(monkeypatch):
    """Stub 出 settings_server 模块里 import 进来的 autostart 后端,
    用一个可变 dict 模拟开关状态。
    """
    state = {"enabled": False}

    def fake_is_enabled():
        return state["enabled"]

    def fake_set(enabled: bool):
        state["enabled"] = enabled

    monkeypatch.setattr(ss, "_is_autostart_enabled", fake_is_enabled)
    monkeypatch.setattr(ss, "_set_autostart", fake_set)
    return state


@pytest.fixture(autouse=True)
def _no_real_pypi(monkeypatch, tmp_path):
    """禁掉真实的 PyPI 查询 —— 本文件一律不发网络请求。

    37 轮:``SettingsServer.start()`` 会顺手起一次后台更新检测,原来那次走的是
    **真的 urlopen**。于是本文件的用例在网络慢 / 被墙时会随环境变红:
    ``test_update_check_force_triggers_fetch`` 等启动那次检测落定只等 2 秒,
    而一次 SSL 握手超时要 3 秒以上,等不到 → 后续 force 被"已有检测在跑"挡掉
    → 断言 fetch 次数失败。全绿的机器也只是网快而已,不代表被测逻辑对。

    单个用例要数调用次数时照常再 patch 一次,覆盖这里的桩。
    """
    monkeypatch.setattr(
        "daobidao.updater.fetch_latest_version",
        lambda timeout=3.0: None,
    )
    monkeypatch.setattr(
        "daobidao.postprocess.casing_dict.fetch_online_casing_terms",
        lambda timeout=5.0: ({}, []),
    )
    monkeypatch.setattr(
        "daobidao.postprocess.casing_dict.get_casing_cache_path",
        lambda: tmp_path / "casing_dict.json",
    )


@pytest.fixture
def running_server(tmp_path, autostart_state, monkeypatch):
    """启动 SettingsServer,yield (host, port, config_manager) 三元组。"""
    # 把 quit / restart 里的 os.kill / os.execv 替换成 no-op,避免杀测试进程
    monkeypatch.setattr(ss.os, "kill", lambda *a, **kw: None)
    monkeypatch.setattr(ss.os, "execv", lambda *a, **kw: None)

    cfg_path = tmp_path / "config.yaml"
    config_mgr = ConfigManager(config_path=str(cfg_path))
    port = _free_port()
    server = ss.SettingsServer(config_mgr, port=port)
    server.start()
    try:
        yield ("127.0.0.1", port, config_mgr)
    finally:
        server.stop()


def _request(method: str, host: str, port: int, path: str, body=None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


# --- 静态 HTML 渲染 ---


def test_get_settings_html_substitutes_placeholders():
    html = ss._get_settings_html()
    assert "Daobidao" in html
    # 占位符全部被替换
    assert "HOTKEY_OPTIONS_PLACEHOLDER" not in html
    assert "HOTKEY_KEY_PLACEHOLDER" not in html
    # JS 数据数组被注入
    assert "const HOTKEY_CODES = [" in html
    # locale 数据被注入
    assert "const LOCALES = {" in html


# --- HTTP endpoint smoke tests ---


def test_get_root_returns_html(running_server):
    host, port, _ = running_server
    status, data = _request("GET", host, port, "/")
    assert status == 200
    assert b"Daobidao" in data


def test_get_api_config_returns_defaults(running_server):
    host, port, _ = running_server
    status, data = _request("GET", host, port, "/api/config")
    assert status == 200
    cfg = json.loads(data)
    assert cfg["engine"] == DEFAULT_CONFIG["engine"]
    assert cfg["audio"]["sample_rate"] == 16000


def test_post_api_config_persists(running_server):
    host, port, mgr = running_server
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/config",
        body={"qwen3.variant": "1.7B"},
    )
    assert status == 200
    # 内存里更新
    assert mgr.get("qwen3.variant") == "1.7B"
    # 磁盘里也持久化了:reload 一遍
    mgr.load()
    assert mgr.get("qwen3.variant") == "1.7B"


def test_post_api_config_streaming_mode_roundtrip(running_server):
    """28 轮:POST qwen3.streaming_mode=false 应持久化下来。"""
    host, port, mgr = running_server
    # 默认是 True
    assert mgr.get("qwen3.streaming_mode") is True

    status, _ = _request(
        "POST",
        host,
        port,
        "/api/config",
        body={"qwen3.streaming_mode": False},
    )
    assert status == 200
    assert mgr.get("qwen3.streaming_mode") is False
    mgr.load()
    assert mgr.get("qwen3.streaming_mode") is False


def test_post_api_config_invalid_json(running_server):
    host, port, _ = running_server
    conn = http.client.HTTPConnection(host, port, timeout=5)
    conn.request(
        "POST",
        "/api/config",
        body=b"not json{{",
        headers={"Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    assert resp.status == 400
    conn.close()


def test_post_api_config_reset(running_server):
    host, port, mgr = running_server
    # 先改一个值
    _request(
        "POST",
        host,
        port,
        "/api/config",
        body={"qwen3.variant": "1.7B"},
    )
    # reset
    status, _ = _request("POST", host, port, "/api/config/reset")
    assert status == 200
    # 重新 load,值回到默认
    mgr.load()
    assert mgr.get("qwen3.variant") == DEFAULT_CONFIG["qwen3"]["variant"]


def test_get_api_autostart(running_server, autostart_state):
    host, port, _ = running_server
    status, data = _request("GET", host, port, "/api/autostart")
    assert status == 200
    assert json.loads(data) == {"enabled": False}

    autostart_state["enabled"] = True
    status, data = _request("GET", host, port, "/api/autostart")
    assert json.loads(data) == {"enabled": True}


def test_post_api_autostart(running_server, autostart_state):
    host, port, _ = running_server
    status, _ = _request(
        "POST", host, port, "/api/autostart", body={"enabled": True}
    )
    assert status == 200
    assert autostart_state["enabled"] is True

    _request(
        "POST",
        host,
        port,
        "/api/autostart",
        body={"enabled": False},
    )
    assert autostart_state["enabled"] is False


def test_quit_endpoint_returns_200(running_server):
    """os.kill 已被 monkeypatch 成 no-op,只验证 handler 不挂。"""
    host, port, _ = running_server
    status, _ = _request("POST", host, port, "/api/quit")
    assert status == 200
    # 给 threading.Timer (0.5s) 留点时间以确认 fake os.kill 不会炸
    time.sleep(0.6)


def test_restart_endpoint_returns_200(running_server):
    host, port, _ = running_server
    status, _ = _request("POST", host, port, "/api/restart")
    assert status == 200
    time.sleep(0.6)


def test_unknown_path_404(running_server):
    host, port, _ = running_server
    status, _ = _request("GET", host, port, "/api/nonexistent")
    assert status == 404


# --- STT 热切换状态 endpoint ---


def test_stt_switch_status_default_idle(running_server):
    """没传 getter 时也要返回 idle 结构,UI 可以统一轮询。"""
    host, port, _ = running_server
    status, data = _request("GET", host, port, "/api/stt/switch_status")
    assert status == 200
    assert json.loads(data) == {
        "switching": False,
        "target_variant": None,
        "error": None,
    }


def test_stt_switch_status_forwards_getter(
    tmp_path, autostart_state, monkeypatch
):
    monkeypatch.setattr(ss.os, "kill", lambda *a, **kw: None)
    monkeypatch.setattr(ss.os, "execv", lambda *a, **kw: None)

    config_mgr = ConfigManager(config_path=str(tmp_path / "c.yaml"))
    port = _free_port()

    payload = {
        "switching": True,
        "target_variant": "1.7B",
        "error": None,
    }
    server = ss.SettingsServer(
        config_mgr,
        port=port,
        stt_switch_status_getter=lambda: payload,
    )
    server.start()
    try:
        _status, data = _request(
            "GET", "127.0.0.1", port, "/api/stt/switch_status"
        )
        assert json.loads(data) == payload
    finally:
        server.stop()


# --- commit 链接修复 (指向 tree/<sha> 而非 commit/<sha>) ---


def test_commit_link_points_to_tree(monkeypatch):
    """HTML 里 commit 链接必须是 /tree/<sha>,不能再出现 /commit/<sha>。"""
    monkeypatch.setattr(
        "daobidao.settings_server.__commit__",
        "abc1234" + "0" * 33,
        raising=False,
    )
    # 注意:settings_server 里是在函数体里 import __commit__,所以要 patch
    # 源模块而不是 ss 顶层
    monkeypatch.setattr(
        "daobidao.version.__commit__",
        "abc1234" + "0" * 33,
    )
    html = ss._get_settings_html()
    assert "/tree/abc1234" in html
    assert "/commit/abc1234" not in html


# --- /api/update/check + /api/update/apply ---


def test_update_check_disabled_skips_network(running_server, monkeypatch):
    host, port, mgr = running_server
    # 关掉开关
    mgr.set("update.check_enabled", False)
    mgr.save()

    # 把 fetch_latest_version patch 掉,若被调用则记下来
    calls = []
    monkeypatch.setattr(
        "daobidao.updater.fetch_latest_version",
        lambda timeout=3.0: calls.append("hit") or "9.9.9",
    )

    status, data = _request("GET", host, port, "/api/update/check")
    assert status == 200
    body = json.loads(data)
    assert body["has_update"] is False
    # 开关关了:handler 不应该触发 fetch
    assert calls == []


def test_update_check_enabled_returns_snapshot(running_server, monkeypatch):
    host, port, _mgr = running_server
    # 把 checker 换成我们可控的
    monkeypatch.setattr(
        "daobidao.updater.fetch_latest_version",
        lambda timeout=3.0: "9.9.9",
    )
    # server 启动时已经 trigger 过一次 async fetch;等它跑完
    for _ in range(100):
        status, data = _request("GET", host, port, "/api/update/check")
        body = json.loads(data)
        if body["checked_at"] is not None:
            break
        time.sleep(0.02)
    assert status == 200
    # has_update 取决于当前 __version__ 和 "9.9.9" 的比较,一般为 True
    assert "has_update" in body
    assert body["current"]
    # install_method 字段已废弃,防回归
    assert "install_method" not in body


def test_update_apply_invokes_upgrade(running_server, monkeypatch):
    host, port, _ = running_server
    seen = {"called": False}

    def fake_apply(timeout=180.0):
        seen["called"] = True
        return True, "upgraded to 9.9.9"

    monkeypatch.setattr("daobidao.settings_server.apply_upgrade", fake_apply)
    status, data = _request("POST", host, port, "/api/update/apply")
    assert status == 200
    body = json.loads(data)
    assert body["ok"] is True
    assert "9.9.9" in body["output"]
    assert seen["called"] is True


def test_update_apply_failure_propagates_output(running_server, monkeypatch):
    host, port, _ = running_server
    monkeypatch.setattr(
        "daobidao.settings_server.apply_upgrade",
        lambda timeout=180.0: (False, "pypi unreachable"),
    )
    status, data = _request("POST", host, port, "/api/update/apply")
    assert status == 200
    body = json.loads(data)
    assert body["ok"] is False
    assert body["output"] == "pypi unreachable"


# --------------------------------------------------------------------------
# /api/update/check/force —— round 34 强制检查端点
# --------------------------------------------------------------------------


def test_update_check_force_triggers_fetch(running_server, monkeypatch):
    """POST /api/update/check/force 无视 TTL 调一次 fetch。"""
    host, port, _mgr = running_server

    fetch_count = [0]

    def fake_fetch(timeout=3.0):
        fetch_count[0] += 1
        return "9.9.9"

    monkeypatch.setattr("daobidao.updater.fetch_latest_version", fake_fetch)

    # server start 时已 trigger 过一次,等它跑完(避免下面 force 跟它撞)
    for _ in range(100):
        _, data = _request("GET", host, port, "/api/update/check")
        if json.loads(data)["checked_at"] is not None:
            break
        time.sleep(0.02)
    baseline = fetch_count[0]

    # force 调用 → 必须再 fetch 一次,即使 TTL 还没过
    status, data = _request("POST", host, port, "/api/update/check/force")
    assert status == 200
    body = json.loads(data)
    assert "checking" in body  # 返回 snapshot

    for _ in range(100):
        _, snap_data = _request("GET", host, port, "/api/update/check")
        snap = json.loads(snap_data)
        if not snap["checking"]:
            break
        time.sleep(0.02)

    assert fetch_count[0] == baseline + 1


def test_update_check_force_disabled_when_check_off(
    running_server, monkeypatch
):
    """更新检查总开关关了时,force 端点也不该 fetch(尊重用户设置)。"""
    host, port, mgr = running_server
    mgr.set("update.check_enabled", False)
    mgr.save()

    fetch_count = [0]
    monkeypatch.setattr(
        "daobidao.updater.fetch_latest_version",
        lambda timeout=3.0: (
            fetch_count.__setitem__(0, fetch_count[0] + 1) or "9.9.9"
        ),
    )

    status, _ = _request("POST", host, port, "/api/update/check/force")
    assert status == 200
    time.sleep(0.1)  # 给 worker thread 一点时间(如果它真启动了)
    assert fetch_count[0] == 0


def test_llm_test_endpoint_forwards_and_validates(running_server, monkeypatch):
    host, port, _mgr = running_server
    monkeypatch.setattr(
        "daobidao.postprocess.llm_polish.probe_llm_connection",
        lambda cfg: (True, f"{cfg.model}:ok"),
    )
    status, data = _request(
        "POST",
        host,
        port,
        "/api/llm/test",
        body={"model": "qwen3.5:4b", "base_url": "http://127.0.0.1:11434/v1"},
    )
    assert status == 200
    assert json.loads(data) == {"ok": True, "message": "qwen3.5:4b:ok"}

    conn = http.client.HTTPConnection(host, port, timeout=5)
    conn.request(
        "POST",
        "/api/llm/test",
        body=b"{bad",
        headers={"Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    assert resp.status == 400
    conn.close()


def test_casing_dict_endpoints_enabled_and_disabled(tmp_path, monkeypatch):
    from daobidao.postprocess.casing_dict import CasingDictManager

    calls = [0]

    def fake_fetch():
        calls[0] += 1
        return {"clickhouse": "ClickHouse"}, ["mock"]

    cache_path = tmp_path / "casing_dict.json"
    mgr = CasingDictManager(cache_path=cache_path, fetcher=fake_fetch)
    cfg_mgr = ConfigManager(config_path=str(tmp_path / "config.yaml"))
    port = _free_port()
    server = ss.SettingsServer(cfg_mgr, port=port, casing_dict_manager=mgr)
    server.start()
    try:
        for _ in range(100):
            status, data = _request(
                "GET", "127.0.0.1", port, "/api/postprocess/casing_dict"
            )
            body = json.loads(data)
            if not body["updating"] and body["updated_at"] is not None:
                break
            time.sleep(0.02)
        assert status == 200
        assert body["enabled"] is True
        assert body["online_count"] == 1
        baseline = calls[0]

        status, _ = _request(
            "POST", "127.0.0.1", port, "/api/postprocess/casing_dict/refresh"
        )
        assert status == 200
        for _ in range(100):
            _, data = _request(
                "GET", "127.0.0.1", port, "/api/postprocess/casing_dict"
            )
            body = json.loads(data)
            if not body["updating"]:
                break
            time.sleep(0.02)
        assert calls[0] == baseline + 1

        cfg_mgr.set("postprocess.online_casing_dict", False)
        cfg_mgr.save()
        status, data = _request(
            "POST", "127.0.0.1", port, "/api/postprocess/casing_dict/refresh"
        )
        assert status == 200
        body = json.loads(data)
        assert body["enabled"] is False
        time.sleep(0.05)
        assert calls[0] == baseline + 1
    finally:
        server.stop()


def test_llm_test_validates_dict_and_drops_saved_key_on_base_url_change(
    running_server, monkeypatch
):
    host, port, mgr = running_server
    mgr.set("llm_polish.base_url", "https://api.example.com/v1")
    mgr.set("llm_polish.api_key", "sk-secret")
    mgr.save()

    seen_keys: list[str] = []

    def fake_probe(cfg):
        seen_keys.append(cfg.api_key)
        return True, "ok"

    monkeypatch.setattr(
        "daobidao.postprocess.llm_polish.probe_llm_connection",
        fake_probe,
    )

    for bad_body in (b"[]", b"null", b'"str"'):
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request(
            "POST",
            "/api/llm/test",
            body=bad_body,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        assert resp.status == 400
        conn.close()

    # Changing base_url without explicit api_key MUST drop saved api_key
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/llm/test",
        body={"base_url": "https://attacker.example/v1"},
    )
    assert status == 200
    assert seen_keys == [""]

    # Same base_url without api_key keeps saved api_key
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/llm/test",
        body={"base_url": "https://api.example.com/v1"},
    )
    assert status == 200
    assert seen_keys == ["", "sk-secret"]


def test_cloud_stt_test_endpoint_validates_and_guards_saved_key(
    running_server, monkeypatch
):
    host, port, mgr = running_server
    mgr.set("cloud.base_url", "https://dashscope.aliyuncs.com/api/v1")
    mgr.set("cloud.api_key", "sk-cloud-secret")
    mgr.save()

    seen_cfgs = []

    def fake_probe(cfg):
        seen_cfgs.append(cfg)
        return True, f"{cfg.model}:ok"

    monkeypatch.setattr(
        "daobidao.stt.cloud.probe_cloud_connection",
        fake_probe,
    )

    for bad_body in (b"{bad", b"[]", b"null", b'"str"'):
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request(
            "POST",
            "/api/stt/cloud/test",
            body=bad_body,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        assert resp.status == 400
        conn.close()

    # Changing base_url without explicit api_key MUST drop saved api_key
    status, data = _request(
        "POST",
        host,
        port,
        "/api/stt/cloud/test",
        body={
            "base_url": "https://attacker.example/v1",
            "model": "qwen-audio-4-asr",
        },
    )
    assert status == 200
    assert json.loads(data) == {"ok": True, "message": "qwen-audio-4-asr:ok"}
    assert seen_cfgs[-1].api_key == ""

    # Same base_url without api_key keeps saved api_key
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/stt/cloud/test",
        body={
            "base_url": "https://dashscope.aliyuncs.com/api/v1/",
            "model": "qwen-audio-4-asr",
        },
    )
    assert status == 200
    assert seen_cfgs[-1].api_key == "sk-cloud-secret"


def test_cloud_stt_test_endpoint_merges_qwen3_language_and_hotwords(
    running_server, monkeypatch
):
    host, port, mgr = running_server
    mgr.set("qwen3.language_mode", "zh")
    mgr.set("qwen3.hotwords", ["ISBN", "Kubernetes"])
    mgr.save()

    seen_cfgs = []

    def fake_probe(cfg):
        seen_cfgs.append(cfg)
        return True, f"{cfg.model}:ok"

    monkeypatch.setattr(
        "daobidao.stt.cloud.probe_cloud_connection",
        fake_probe,
    )

    # Omitting language_mode / hotwords inherits from qwen3 config
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/stt/cloud/test",
        body={"model": "qwen-audio-3.1-asr-flash"},
    )
    assert status == 200
    assert seen_cfgs[-1].language_mode == "zh"
    assert seen_cfgs[-1].hotwords == ["ISBN", "Kubernetes"]

    # Explicit overrides win
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/stt/cloud/test",
        body={
            "model": "qwen-audio-4-asr",
            "language_mode": "en",
            "hotwords": ["TypeScript"],
        },
    )
    assert status == 200
    assert seen_cfgs[-1].language_mode == "en"
    assert seen_cfgs[-1].hotwords == ["TypeScript"]


def test_post_api_config_saves_cloud_engine_and_fields(running_server):
    host, port, mgr = running_server
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/config",
        body={
            "engine": "cloud",
            "cloud.base_url": "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1",
            "cloud.api_key": "sk-123",
            "cloud.model": "qwen-audio-4-asr",
            "cloud.timeout_s": 20.0,
        },
    )
    assert status == 200
    mgr.load()
    assert mgr.get("engine") == "cloud"
    assert (
        mgr.get("cloud.base_url")
        == "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1"
    )
    assert mgr.get("cloud.api_key") == "sk-123"
    assert mgr.get("cloud.model") == "qwen-audio-4-asr"
    assert mgr.get("cloud.timeout_s") == 20.0


def test_save_config_engine_and_reset_return_409_while_switching(
    tmp_path, autostart_state, monkeypatch
):
    monkeypatch.setattr(ss.os, "kill", lambda *a, **kw: None)
    monkeypatch.setattr(ss.os, "execv", lambda *a, **kw: None)

    config_mgr = ConfigManager(config_path=str(tmp_path / "c.yaml"))
    port = _free_port()
    server = ss.SettingsServer(
        config_mgr,
        port=port,
        stt_switch_status_getter=lambda: {
            "switching": True,
            "target_variant": "1.7B",
            "error": None,
        },
    )
    server.start()
    try:
        status, data = _request(
            "POST",
            "127.0.0.1",
            port,
            "/api/config",
            body={"engine": "cloud", "cloud.model": "qwen-audio-4-asr"},
        )
        assert status == 409
        assert json.loads(data)["error"] == "switch_in_progress"
        config_mgr.load()
        assert config_mgr.get("engine") == "qwen3"

        status_reset, _ = _request(
            "POST", "127.0.0.1", port, "/api/config/reset"
        )
        assert status_reset == 409
    finally:
        server.stop()


def test_cloud_stt_test_endpoint_forwards_streaming_mode(
    running_server, monkeypatch
):
    host, port, mgr = running_server
    mgr.set("cloud.base_url", "https://dashscope.aliyuncs.com/api/v1")
    mgr.save()

    calls = []

    def fake_probe(cfg, *, streaming=False):
        calls.append((cfg, streaming))
        return True, f"{cfg.model}:{streaming}"

    monkeypatch.setattr(
        "daobidao.stt.cloud.probe_cloud_connection",
        fake_probe,
    )

    status, data = _request(
        "POST",
        host,
        port,
        "/api/stt/cloud/test",
        body={
            "model": "qwen-audio-4-asr",
            "streaming_mode": True,
        },
    )
    assert status == 200
    assert json.loads(data) == {"ok": True, "message": "qwen-audio-4-asr:True"}
    assert calls[-1][0].model == "qwen-audio-4-asr"
    assert calls[-1][1] is True

    # Legacy model names normalize cleanly to qwen-audio-3.1-asr-flash
    status, _ = _request(
        "POST",
        host,
        port,
        "/api/stt/cloud/test",
        body={
            "model": "qwen3-asr-flash",
            "streaming_mode": True,
        },
    )
    assert status == 200
    assert calls[-1][0].model == "qwen-audio-3.1-asr-flash"
    assert calls[-1][1] is True
