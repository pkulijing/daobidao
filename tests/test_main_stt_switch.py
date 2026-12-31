"""测试 WhisperInput 的 STT 热切换逻辑。

核心不变量:
1. 切换在后台线程进行,on_config_changed 立刻返回
2. 切换完成后 self.stt 被原子替换为新实例
3. 并发切换请求被忽略(第二次调用直接 return)
4. 切换失败时旧 self.stt 保留,error 字段记录在状态里
5. 相同 variant 立刻返回,不启动 worker
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from daobidao.__main__ import WhisperInput


@pytest.fixture
def wi(monkeypatch):
    """构造一个 WhisperInput,stt 是带 variant 属性的 Mock。"""
    fake_stt = MagicMock()
    fake_stt.variant = "0.6B"
    monkeypatch.setattr(
        "daobidao.__main__.create_stt_engine",
        lambda cfg: fake_stt,
    )
    instance = WhisperInput(
        {
            "audio": {"sample_rate": 16000, "channels": 1},
            "sound": {"enabled": False},
            "tray_status": {"enabled": False},
            "overlay": {"enabled": False},
        }
    )
    yield instance
    instance.stop_worker(timeout=1.0)


def _wait_until_not_switching(wi, timeout: float = 3.0) -> dict:
    """轮询 stt_switch_status 直到 switching=False。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = wi.stt_switch_status()
        if not status["switching"]:
            return status
        time.sleep(0.02)
    raise AssertionError(f"switch never completed; last={status}")


def test_initial_switch_status_is_idle(wi: WhisperInput):
    status = wi.stt_switch_status()
    assert status == {
        "switching": False,
        "target_variant": None,
        "error": None,
    }


def test_switch_same_variant_is_noop(wi: WhisperInput):
    wi._switch_stt_variant("0.6B")
    # Same-variant path returns immediately without toggling switching=True
    status = wi.stt_switch_status()
    assert status["switching"] is False
    assert status["target_variant"] is None


def test_switch_success_replaces_stt(wi: WhisperInput):
    new_stt = MagicMock()
    new_stt.variant = "1.7B"

    with patch(
        "daobidao.stt.qwen3.Qwen3ASRSTT", return_value=new_stt
    ) as mock_cls:
        wi._switch_stt_variant("1.7B")
        status = _wait_until_not_switching(wi)

    mock_cls.assert_called_once_with(variant="1.7B")
    new_stt.load.assert_called_once()
    assert wi.stt is new_stt
    assert status == {
        "switching": False,
        "target_variant": None,
        "error": None,
    }


def test_switch_failure_preserves_old_stt(wi: WhisperInput):
    old_stt = wi.stt

    with patch(
        "daobidao.stt.qwen3.Qwen3ASRSTT",
        side_effect=RuntimeError("network down"),
    ):
        wi._switch_stt_variant("1.7B")
        status = _wait_until_not_switching(wi)

    assert wi.stt is old_stt  # 旧实例保留
    assert status["switching"] is False
    assert status["target_variant"] is None
    assert "network down" in status["error"]


def test_switch_concurrent_request_rejected(wi: WhisperInput):
    """切换途中再次请求会被忽略 —— 通过一个慢 load 制造窗口。"""
    start = threading.Event()
    unblock = threading.Event()

    def slow_stt(variant):
        fake = MagicMock()
        fake.variant = variant

        def slow_load():
            start.set()
            unblock.wait(timeout=5.0)

        fake.load = slow_load
        return fake

    with patch(
        "daobidao.stt.qwen3.Qwen3ASRSTT", side_effect=slow_stt
    ) as mock_cls:
        wi._switch_stt_variant("1.7B")
        assert start.wait(timeout=2.0), "first switch never started"

        # 此时 first switch 还在 load 里,second switch 应该被丢弃
        wi._switch_stt_variant("0.6B")
        assert mock_cls.call_count == 1, (
            "second switch should have been ignored while first runs"
        )

        unblock.set()
        _wait_until_not_switching(wi)

    # 只有第一次的 variant 生效
    assert wi.stt.variant == "1.7B"


def test_on_config_changed_triggers_switch(wi: WhisperInput):
    new_stt = MagicMock()
    new_stt.variant = "1.7B"

    with patch(
        "daobidao.stt.qwen3.Qwen3ASRSTT", return_value=new_stt
    ) as mock_cls:
        wi.on_config_changed({"qwen3.variant": "1.7B"})
        _wait_until_not_switching(wi)

    mock_cls.assert_called_once_with(variant="1.7B")
    assert wi.stt is new_stt


def test_on_config_changed_without_variant_does_not_switch(
    wi: WhisperInput,
):
    with patch("daobidao.stt.qwen3.Qwen3ASRSTT") as mock_cls:
        wi.on_config_changed({"sound.enabled": True})
        # 无 qwen3.variant key,不应构造新 STT
        assert mock_cls.call_count == 0
    assert wi.stt_switch_status()["switching"] is False


def test_switch_status_target_variant_during_switch(wi: WhisperInput):
    """切换进行中时 status 里 target_variant 反映目标值。"""
    start = threading.Event()
    unblock = threading.Event()

    def slow_stt(variant):
        fake = MagicMock()
        fake.variant = variant

        def slow_load():
            start.set()
            unblock.wait(timeout=5.0)

        fake.load = slow_load
        return fake

    with patch("daobidao.stt.qwen3.Qwen3ASRSTT", side_effect=slow_stt):
        wi._switch_stt_variant("1.7B")
        assert start.wait(timeout=2.0)

        status = wi.stt_switch_status()
        assert status["switching"] is True
        assert status["target_variant"] == "1.7B"
        assert status["error"] is None

        unblock.set()
        _wait_until_not_switching(wi)


def test_switch_engine_qwen3_to_cloud_and_configure_in_place(wi: WhisperInput):
    cloud_stt = MagicMock()
    cloud_stt.engine_name = "cloud"

    with patch(
        "daobidao.__main__.create_stt_engine", return_value=cloud_stt
    ) as mock_factory:
        wi.on_config_changed(
            {
                "engine": "cloud",
                "cloud.base_url": "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1",
                "cloud.api_key": "sk-live",
                "cloud.model": "qwen-audio-3.1-asr-flash",
                "cloud.timeout_s": 20.0,
            }
        )
        status = _wait_until_not_switching(wi)

    assert status == {
        "switching": False,
        "target_variant": None,
        "error": None,
    }
    mock_factory.assert_called_once()
    cloud_stt.load.assert_called_once()
    assert wi.stt is cloud_stt
    assert wi.config["engine"] == "cloud"

    # Updating cloud fields or shared hotwords updates in-place without reload
    cloud_stt.configure.reset_mock()
    with patch("daobidao.stt.qwen3.Qwen3ASRSTT") as mock_local:
        wi.on_config_changed(
            {
                "cloud.model": "whisper-large-v3-turbo",
                "qwen3.hotwords": ["Rust"],
            }
        )
        # Changing qwen3.variant while on cloud MUST NOT load local ONNX
        wi.on_config_changed({"qwen3.variant": "1.7B"})

    mock_local.assert_not_called()
    assert cloud_stt.configure.call_count == 1
    assert cloud_stt.configure.call_args.kwargs["model"] == (
        "whisper-large-v3-turbo"
    )
    assert cloud_stt.configure.call_args.kwargs["hotwords"] == ["Rust"]


def test_switch_engine_cloud_back_to_qwen3_and_reset(wi: WhisperInput):
    from daobidao.config_manager import DEFAULT_CONFIG

    cloud_stt = MagicMock()
    cloud_stt.engine_name = "cloud"
    wi.stt = cloud_stt
    wi.config["engine"] = "cloud"
    wi.config["qwen3"] = {"variant": "1.7B", "language_mode": "en"}

    local_stt = MagicMock()
    local_stt.variant = "1.7B"
    local_stt.cache_root = None

    with patch(
        "daobidao.stt.qwen3.Qwen3ASRSTT", return_value=local_stt
    ) as mock_cls:
        wi.on_config_changed({"engine": "qwen3"})
        status = _wait_until_not_switching(wi)

    mock_cls.assert_called_once_with(variant="1.7B")
    local_stt.load.assert_called_once()
    assert wi.stt is local_stt
    assert status == {
        "switching": False,
        "target_variant": None,
        "error": None,
    }

    # Resetting full DEFAULT_CONFIG from cloud switches back to local 0.6B
    wi.stt = cloud_stt
    wi.config["engine"] = "cloud"
    reset_local = MagicMock()
    reset_local.variant = "0.6B"
    reset_local.cache_root = None

    with patch(
        "daobidao.stt.qwen3.Qwen3ASRSTT", return_value=reset_local
    ) as mock_cls:
        wi.on_config_changed(DEFAULT_CONFIG)
        status = _wait_until_not_switching(wi)

    mock_cls.assert_called_once_with(variant="0.6B")
    assert wi.stt is reset_local
    assert status["error"] is None


def test_create_stt_engine_cloud_integration():
    """真实调用 create_stt_engine('cloud') 验证跨节装配且不污染原 dict。"""
    from daobidao.__main__ import create_stt_engine
    from daobidao.stt.cloud import CloudASRSTT

    cloud_dict = {
        "base_url": "https://ws123.cn-beijing.maas.aliyuncs.com/api/v1",
        "api_key": "sk-test",
        "model": "qwen-audio-4-asr",
    }
    config = {
        "engine": "cloud",
        "cloud": cloud_dict,
        "qwen3": {"language_mode": "en", "hotwords": ["Rust", "daobidao"]},
    }
    stt = create_stt_engine(config)
    assert isinstance(stt, CloudASRSTT)
    assert stt.engine_name == "cloud"
    assert stt.supports_streaming is True
    assert stt.config.model == "qwen-audio-4-asr"
    assert stt.config.language_mode == "en"
    assert stt.config.hotwords == ["Rust", "daobidao"]
    assert "hotwords" not in cloud_dict
    assert "language_mode" not in cloud_dict


def test_on_config_changed_routes_by_active_stt_not_target_engine(
    wi: WhisperInput,
):
    """self.config['engine']=='cloud' 但 self.stt 仍是 Qwen3ASRSTT 时，
    改 cloud.* / hotwords 不能向 Qwen3ASRSTT.configure 传云端关键字参数。
    """
    from daobidao.stt.qwen3 import Qwen3ASRSTT

    real_qwen = MagicMock(spec=Qwen3ASRSTT)
    real_qwen.variant = "0.6B"

    def strict_configure(*, language_mode=None, hotwords=None):
        return (language_mode, hotwords)

    real_qwen.configure.side_effect = strict_configure
    wi.stt = real_qwen
    wi.config["engine"] = "cloud"

    wi.on_config_changed(
        {"cloud.model": "whisper-large-v3-turbo", "qwen3.hotwords": ["Rust"]}
    )
    real_qwen.configure.assert_called_once_with(
        language_mode=None, hotwords=["Rust"]
    )


def test_switch_engine_failure_rolls_back_config_and_invokes_callback(
    wi: WhisperInput,
):
    """engine 切换失败时必须回滚 self.config['engine'] 并通知持久化回调。"""
    rollbacks: list[tuple[str, str]] = []
    wi.set_engine_rollback_callback(
        lambda failed, prev: rollbacks.append((failed, prev))
    )

    cloud_stt = MagicMock()
    cloud_stt.engine_name = "cloud"
    wi.stt = cloud_stt
    wi.config["engine"] = "cloud"

    with patch(
        "daobidao.stt.qwen3.Qwen3ASRSTT",
        side_effect=RuntimeError("offline"),
    ):
        wi.on_config_changed({"engine": "qwen3"})
        status = _wait_until_not_switching(wi)

    assert wi.stt is cloud_stt
    assert wi.config["engine"] == "cloud"
    assert rollbacks == [("qwen3", "cloud")]
    assert "offline" in status["error"]


def test_combo_engine_update_applies_fields_when_switch_just_finished(
    wi: WhisperInput,
):
    """若切换刚刚完成导致 _switch_stt_engine 命中 same-engine，
    组合请求里的 cloud.model 等字段仍应原地 configure() 生效。
    """
    cloud_stt = MagicMock()
    cloud_stt.engine_name = "cloud"
    wi.stt = cloud_stt
    wi.config["engine"] = "cloud"

    # 模拟锁外看到 old_engine='qwen3'，进 _switch_stt_engine 时已是 'cloud'
    calls = {"n": 0}
    real_current = wi._current_engine

    def racing_current():
        calls["n"] += 1
        if calls["n"] == 1:
            return "qwen3"
        return real_current()

    with patch.object(wi, "_current_engine", side_effect=racing_current):
        wi.on_config_changed(
            {"engine": "cloud", "cloud.model": "m2", "qwen3.hotwords": ["Go"]}
        )

    cloud_stt.configure.assert_called_once()
    assert cloud_stt.configure.call_args.kwargs["model"] == "m2"
    assert cloud_stt.configure.call_args.kwargs["hotwords"] == ["Go"]


def test_in_flight_streaming_survives_switch_to_cloud(
    wi: WhisperInput, monkeypatch
):
    """流式录音期间切到 cloud，本轮 stream_step 仍走启动流式时的本地引擎。"""
    import numpy as np

    from daobidao.stt.base import StreamEvent

    local_stt = MagicMock()
    local_stt.supports_streaming = True
    local_stt.variant = "0.6B"
    local_stt.stream_step.return_value = StreamEvent(
        committed_delta="你好", pending_text="", is_final=True
    )
    wi.stt = local_stt
    wi._stream_stt = local_stt
    wi._stream_state = {"fake": True}

    cloud_stt = MagicMock()
    cloud_stt.engine_name = "cloud"
    cloud_stt.supports_streaming = False
    cloud_stt.stream_step.side_effect = NotImplementedError

    pasted: list[str] = []
    monkeypatch.setattr("daobidao.__main__.type_text", pasted.append)

    # 模拟录音中途 self.stt 已热切换到 cloud
    wi.stt = cloud_stt
    wi._do_stream_step(np.zeros(1600, dtype=np.float32), is_last=True)

    local_stt.stream_step.assert_called_once()
    cloud_stt.stream_step.assert_not_called()
    assert pasted == ["你好"]
    assert wi._stream_stt is None


def test_switch_engine_failure_rollback_runs_while_switching_and_persists_with_shared_dict(
    tmp_path, monkeypatch
):
    """即使 wi.config 与 config_mgr.config 共享同一 dict，失败回滚也必须在
    switching=False 之前执行并成功把磁盘写回 prev_engine。
    """
    from daobidao.config_manager import ConfigManager

    cfg_path = tmp_path / "c.yaml"
    cfg_mgr = ConfigManager(config_path=str(cfg_path))
    cfg_mgr.set("engine", "cloud")
    cfg_mgr.save()

    cloud_stt = MagicMock()
    cloud_stt.engine_name = "cloud"
    monkeypatch.setattr(
        "daobidao.__main__.create_stt_engine",
        lambda cfg: cloud_stt,
    )
    wi = WhisperInput(cfg_mgr.config)
    seen_switching: list[bool] = []

    def _rollback(failed: str, prev: str) -> None:
        seen_switching.append(wi.stt_switch_status()["switching"])
        cfg_mgr.compare_and_set_and_save("engine", failed, prev)

    wi.set_engine_rollback_callback(_rollback)
    try:
        # 模拟 HTTP /api/config 就地写入失败目标并触发切换
        cfg_mgr.set("engine", "qwen3")
        cfg_mgr.save()
        with patch(
            "daobidao.stt.qwen3.Qwen3ASRSTT",
            side_effect=RuntimeError("offline"),
        ):
            wi.on_config_changed({"engine": "qwen3"})
            status = _wait_until_not_switching(wi)
    finally:
        wi.stop_worker(timeout=1.0)

    assert seen_switching == [True]
    assert wi.stt is cloud_stt
    assert wi.config["engine"] == "cloud"
    assert cfg_mgr.get("engine") == "cloud"
    reloaded = ConfigManager(config_path=str(cfg_path))
    assert reloaded.get("engine") == "cloud"
    assert "offline" in status["error"]


def test_same_engine_pending_flat_uses_latest_config_under_lock(
    wi: WhisperInput,
):
    """same-engine + pending_flat 分支必须读取锁内最新 config，不能用旧快照。"""
    cloud_stt = MagicMock()
    cloud_stt.engine_name = "cloud"
    wi.stt = cloud_stt
    wi.config["engine"] = "cloud"
    wi.config["cloud"] = {"model": "new"}

    wi._switch_stt_engine(
        "cloud",
        pending_flat={"cloud.model": "old"},
    )
    cloud_stt.configure.assert_called_once()
    assert cloud_stt.configure.call_args.kwargs["model"] == "new"

    # 若调用方误传旧快照关键字参数（应已移除），不能把 model 覆盖回 old
    with pytest.raises(TypeError):
        wi._switch_stt_engine(
            "cloud",
            pending_flat={"cloud.model": "old"},
            cloud_snapshot={"model": "old"},
        )
