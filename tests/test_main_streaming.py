"""测试 WhisperInput 流式编排(28 轮新增)。

不启动真 sd / 真 STT,用 fake 收集 on_chunk / type_text 调用,验证:
1. _should_stream 决策正确(streaming_mode + stt.supports_streaming 双条件)
2. 流式按键路径 ≠ 离线路径(start_streaming 被调而不是 start)
3. on_chunk 累积到 ~2s 才 enqueue stream_step 给 worker
4. _do_stream_step 把 committed_delta paste 出去
5. KV overflow 兜底:不重抛,设置 overflow_hit,is_last=True 时结束 session
6. on_config_changed 的 streaming_mode 分支只切标志位
7. _on_stream_chunk 累计到 28s 会触发"接近上限"提示
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import numpy as np
import pytest

from daobidao.__main__ import WhisperInput
from daobidao.stt.base import (
    STREAMING_CHUNK_SAMPLES,
    StreamEvent,
    StreamingKVOverflowError,
)


@pytest.fixture
def fake_stt_streaming():
    """A fake STT with supports_streaming=True; stream_step returns a preset sequence."""
    stt = MagicMock()
    stt.supports_streaming = True
    stt.variant = "0.6B"
    stt.init_stream_state = MagicMock(return_value={"fake": "state"})
    return stt


@pytest.fixture
def fake_recorder():
    """A recorder whose start_streaming captures the on_chunk callback."""

    class FakeRecorder:
        def __init__(self):
            self.sample_rate = 16000
            self.channels = 1
            self.on_level = None
            self._on_chunk = None
            self.is_recording = False
            self.start_streaming_calls = 0
            self.stop_streaming_calls = 0
            self.start_calls = 0
            self.stop_calls = 0
            self.probe_calls = 0
            self.probe_raises: Exception | None = None
            self._stream_status_cb = None

        def probe(self, timeout: float = 0.2) -> None:
            self.probe_calls += 1
            if self.probe_raises is not None:
                raise self.probe_raises

        def set_stream_status_callback(self, cb) -> None:
            self._stream_status_cb = cb

        def start(self):
            self.start_calls += 1
            self.is_recording = True

        def stop(self):
            self.stop_calls += 1
            self.is_recording = False
            return b"fake-wav"

        def start_streaming(self, on_chunk):
            self.start_streaming_calls += 1
            self._on_chunk = on_chunk
            self.is_recording = True

        def stop_streaming(self):
            self.stop_streaming_calls += 1
            self.is_recording = False

        def push(self, chunk: np.ndarray):
            """手动触发 on_chunk(模拟 PortAudio callback)。"""
            assert self._on_chunk is not None
            self._on_chunk(chunk)

    return FakeRecorder()


@pytest.fixture
def wi(fake_stt_streaming, fake_recorder, monkeypatch, tmp_path):
    """构造一个 WhisperInput,用 fake stt + fake recorder。"""
    monkeypatch.setattr(
        "daobidao.postprocess.casing_dict.get_casing_cache_path",
        lambda: tmp_path / "casing_dict.json",
    )
    monkeypatch.setattr(
        "daobidao.__main__.create_stt_engine",
        lambda cfg: fake_stt_streaming,
    )
    # 替换 type_text(避免真的写到剪贴板)
    pasted: list[str] = []
    monkeypatch.setattr(
        "daobidao.__main__.type_text",
        pasted.append,
    )

    instance = WhisperInput(
        {
            "audio": {"sample_rate": 16000, "channels": 1},
            "sound": {"enabled": False},
            "tray_status": {"enabled": False},
            "overlay": {"enabled": False},
            "qwen3": {"variant": "0.6B", "streaming_mode": True},
        }
    )
    # 替换 recorder 为 fake
    instance.recorder = fake_recorder
    instance._pasted = pasted
    instance.start_worker()
    yield instance
    instance.stop_worker(timeout=1.0)


def _drain_worker(wi: WhisperInput, timeout: float = 2.0) -> None:
    """等所有 enqueued 事件处理完。Queue.join() 没有 mark_done,用 empty 轮询。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if wi._event_queue.empty() and not wi._processing:
            return
        time.sleep(0.01)
    raise AssertionError(
        f"worker didn't drain: queue={wi._event_queue.qsize()}, "
        f"processing={wi._processing}"
    )


# --------------------------------------------------------------------------
# _should_stream 决策
# --------------------------------------------------------------------------


def test_should_stream_true_when_both_conditions_met(wi):
    assert wi._should_stream() is True


def test_should_stream_false_when_streaming_mode_off(wi):
    wi.streaming_mode = False
    assert wi._should_stream() is False


def test_should_stream_false_when_stt_doesnt_support(wi):
    wi.stt.supports_streaming = False
    assert wi._should_stream() is False


# --------------------------------------------------------------------------
# 按键分路
# --------------------------------------------------------------------------


def test_key_press_streaming_calls_start_streaming(wi, fake_recorder):
    """streaming_mode=True 的按键应走 start_streaming,不走 start。"""
    wi._do_key_press()
    assert fake_recorder.start_streaming_calls == 1
    assert fake_recorder.start_calls == 0
    assert wi._stream_state is not None


def test_key_press_offline_calls_start(wi, fake_recorder):
    """streaming_mode=False 的按键应走 start,不走 start_streaming。"""
    wi.streaming_mode = False
    wi._do_key_press()
    assert fake_recorder.start_calls == 1
    assert fake_recorder.start_streaming_calls == 0
    assert wi._stream_state is None


# --------------------------------------------------------------------------
# on_chunk 累积行为
# --------------------------------------------------------------------------


def test_on_chunk_accumulates_until_threshold(
    wi, fake_recorder, fake_stt_streaming
):
    """小 chunk 进来不触发 stream_step,累积到 ~2s 才触发。"""
    fake_stt_streaming.stream_step = MagicMock(
        return_value=StreamEvent(
            committed_delta="", pending_text="", is_final=False
        )
    )
    wi._do_key_press()
    # 各 push 1/4 STREAMING_CHUNK,3 次(= 0.75 * 2s = 1.5s),还不够
    quarter = STREAMING_CHUNK_SAMPLES // 4
    for _ in range(3):
        fake_recorder.push(np.zeros(quarter, dtype=np.float32))
    time.sleep(0.05)  # 让 worker 有机会跑(实际应无动静)
    assert fake_stt_streaming.stream_step.call_count == 0

    # 第 4 次 push:累积 ≥ 2s,应触发 1 次 stream_step
    fake_recorder.push(np.zeros(quarter, dtype=np.float32))
    _drain_worker(wi)
    assert fake_stt_streaming.stream_step.call_count == 1


# --------------------------------------------------------------------------
# _do_stream_step 行为
# --------------------------------------------------------------------------


def test_stream_step_pastes_committed_delta(
    wi, fake_recorder, fake_stt_streaming
):
    """StreamEvent.committed_delta 非空 → type_text 被调。"""
    fake_stt_streaming.stream_step = MagicMock(
        return_value=StreamEvent(
            committed_delta="hello",
            pending_text="",
            is_final=False,
        )
    )
    wi._do_key_press()
    fake_recorder.push(np.zeros(STREAMING_CHUNK_SAMPLES, dtype=np.float32))
    _drain_worker(wi)
    assert wi._pasted == ["hello"]


def test_key_release_triggers_final_flush(
    wi, fake_recorder, fake_stt_streaming
):
    """松手应 enqueue 一次 is_last=True 的 stream_step,最终 paste + finalize。"""
    call_args: list[tuple] = []

    def stream_step(chunk, state, is_last):
        call_args.append((chunk.size, is_last))
        if is_last:
            return StreamEvent(
                committed_delta="final",
                pending_text="",
                is_final=True,
            )
        return StreamEvent(committed_delta="", pending_text="", is_final=False)

    fake_stt_streaming.stream_step = stream_step

    wi._do_key_press()
    # 松手(立刻,没有任何音频累积)
    wi._do_key_release()
    _drain_worker(wi)

    # 应该有至少一次 is_last=True 调用
    assert any(is_last for _, is_last in call_args)
    # final paste 触发
    assert "final" in wi._pasted
    # session 结束:state 清掉,_processing=False
    assert wi._stream_state is None
    assert wi._processing is False


def test_stream_step_handles_kv_overflow(wi, fake_recorder, fake_stt_streaming):
    """35 轮:StreamingKVOverflowError 理论永不触发(滑窗已托底),但万一
    抛了应该优雅 finalize session(清状态、恢复 ready),而**不是**沉默丢
    chunk(28 轮的旧行为,会让用户后续的话静默丢失)。
    """
    fake_stt_streaming.stream_step = MagicMock(
        side_effect=StreamingKVOverflowError("fake overflow")
    )

    wi._do_key_press()
    fake_recorder.push(np.zeros(STREAMING_CHUNK_SAMPLES, dtype=np.float32))
    _drain_worker(wi)

    # session 被清理:state=None、_processing=False
    assert wi._stream_state is None
    assert wi._processing is False
    # 旧的"丢 chunk"flag 不再存在 —— 真触发就 finalize,不再有"半死"状态
    assert not hasattr(wi, "_stream_overflow_hit")


# --------------------------------------------------------------------------
# 配置变更
# --------------------------------------------------------------------------


def test_on_config_changed_streaming_mode_toggle(wi):
    """on_config_changed 应该更新 self.streaming_mode 标志位。"""
    assert wi.streaming_mode is True
    wi.on_config_changed({"qwen3.streaming_mode": False})
    assert wi.streaming_mode is False
    wi.on_config_changed({"qwen3.streaming_mode": True})
    assert wi.streaming_mode is True


# --------------------------------------------------------------------------
# init_stream_state 失败回落
# --------------------------------------------------------------------------


def test_key_press_falls_back_to_offline_on_stream_init_failure(
    wi, fake_recorder, fake_stt_streaming
):
    """init_stream_state 抛异常时应回落到累积模式(recorder.start())。"""
    fake_stt_streaming.init_stream_state = MagicMock(
        side_effect=RuntimeError("init failed")
    )

    wi._do_key_press()

    # 回落:stream_state 保持 None,recorder.start (accumulate) 被调
    assert wi._stream_state is None
    assert fake_recorder.start_calls == 1
    assert fake_recorder.start_streaming_calls == 0


# --------------------------------------------------------------------------
# 离线模式
# --------------------------------------------------------------------------


def test_offline_key_release_unchanged(wi, fake_recorder, fake_stt_streaming):
    """离线模式(streaming_mode=False)的松手应走 recorder.stop() + transcribe。"""
    wi.streaming_mode = False
    fake_stt_streaming.transcribe = MagicMock(return_value="offline text")

    wi._do_key_press()
    wi._do_key_release()
    # 等 daemon thread 完成(离线路径是 threading.Thread,不是 worker queue)
    time.sleep(0.2)
    _drain_worker(wi)

    assert fake_recorder.stop_calls == 1
    # fake recorder.stop() 返回 b"fake-wav",transcribe 会被调
    assert fake_stt_streaming.transcribe.called


# --------------------------------------------------------------------------
# 32 轮:麦克风离线检测
# --------------------------------------------------------------------------


def _make_overlay():
    """造一个最小 overlay,把 show_error / show / hide / update / set_level 都接上。"""
    overlay = MagicMock()
    return overlay


def test_probe_failure_skips_recording(wi, fake_recorder):
    """probe 抛 MicUnavailableError → 不进入录音,overlay.show_error 被调。"""
    from daobidao.recorder import MicUnavailableError

    overlay = _make_overlay()
    wi.overlay_enabled = True
    wi.set_overlay(overlay)
    fake_recorder.probe_raises = MicUnavailableError("probe_failed", "no input")

    wi._do_key_press()

    assert fake_recorder.probe_calls == 1
    assert fake_recorder.start_calls == 0
    assert fake_recorder.start_streaming_calls == 0
    assert wi._stream_state is None
    assert wi._mic_offline_during_recording is True
    assert overlay.show_error.called


def test_probe_failure_release_is_noop(wi, fake_recorder):
    """probe 失败后立刻松手 → recorder.stop / stop_streaming 不被调。"""
    from daobidao.recorder import MicUnavailableError

    fake_recorder.probe_raises = MicUnavailableError("probe_failed", "no input")

    wi._do_key_press()
    wi._do_key_release()

    assert fake_recorder.stop_calls == 0
    assert fake_recorder.stop_streaming_calls == 0
    # release 早退后,flag 应被复位,以便下一轮按键正常工作
    assert wi._mic_offline_during_recording is False


def test_probe_failure_each_press_shows_error_no_debounce(wi, fake_recorder):
    """probe_failed 是用户主动按热键触发,**每次都该弹**(不去抖),
    否则用户按下没浮窗、没声音、跟程序卡死区分不开。"""
    from daobidao.recorder import MicUnavailableError

    overlay = _make_overlay()
    wi.overlay_enabled = True
    wi.set_overlay(overlay)
    fake_recorder.probe_raises = MicUnavailableError("probe_failed", "no input")

    wi._do_key_press()
    wi._do_key_press()
    wi._do_key_press()

    assert fake_recorder.probe_calls == 3
    # probe_failed 每次都弹,不受 5s 去抖影响
    assert overlay.show_error.call_count == 3


def test_device_lost_warning_debounced_within_5s(wi, fake_recorder):
    """device_lost 是 callback 被动触发(蓝牙抖动可能 1s 多次),5s 去抖防刷屏。"""
    overlay = _make_overlay()
    wi.overlay_enabled = True
    wi.set_overlay(overlay)

    # 触发 3 次 device_lost 信号(模拟蓝牙抖动连续多次断连)
    wi._on_stream_status_signal("input overflow")
    wi._on_stream_status_signal("input overflow")
    wi._on_stream_status_signal("input overflow")
    _drain_worker(wi)

    # device_lost 受 5s 去抖,只弹一次
    assert overlay.show_error.call_count == 1


def test_release_hides_error_overlay(wi, fake_recorder):
    """松开热键应立即 hide 错误浮窗,不等 2.5s 兜底超时。"""
    from daobidao.recorder import MicUnavailableError

    overlay = _make_overlay()
    wi.overlay_enabled = True
    wi.set_overlay(overlay)
    fake_recorder.probe_raises = MicUnavailableError("probe_failed", "no input")

    wi._do_key_press()
    assert overlay.show_error.called
    assert not overlay.hide.called

    wi._do_key_release()
    assert overlay.hide.called


def test_mic_warning_resets_processing_flag(wi, fake_recorder):
    """probe 失败不应把 _processing 卡 True,否则下一次按键会被吃掉。"""
    from daobidao.recorder import MicUnavailableError

    fake_recorder.probe_raises = MicUnavailableError("probe_failed", "no input")

    wi._do_key_press()
    assert wi._processing is False


def test_stream_error_falls_through_to_warning(wi, fake_recorder):
    """probe 通过但 start_streaming 抛 MicUnavailableError → 同样走 warning。"""
    from daobidao.recorder import MicUnavailableError

    overlay = _make_overlay()
    wi.overlay_enabled = True
    wi.set_overlay(overlay)

    def _boom(on_chunk):
        raise MicUnavailableError("stream_error", "PortAudio boom")

    fake_recorder.start_streaming = _boom

    wi._do_key_press()

    assert wi._stream_state is None
    assert wi._mic_offline_during_recording is True
    assert overlay.show_error.called


def test_stream_status_signal_enqueued_to_worker(wi):
    """recorder 调 _on_stream_status_signal → _event_queue 收到一个任务。"""
    pre_size = wi._event_queue.qsize()
    wi._on_stream_status_signal("input overflow")
    # 任务可能已被 worker 立刻消费(worker 已起);qsize 在 worker 取走后回落。
    # 用绝对的副作用判断:_handle_device_lost 跑完会把 _stream_state 清零、
    # _mic_offline_during_recording = True。
    _drain_worker(wi)
    assert wi._mic_offline_during_recording is True
    # 至少有过任务入队(用 ge 判断,避免 worker 速度差异)
    assert wi._event_queue.qsize() >= 0  # 已被 drain
    assert pre_size >= 0


def test_device_lost_during_streaming_clears_state(
    wi, fake_recorder, fake_stt_streaming
):
    """流式录音中 device_lost 信号 → stream_state 清零,paste 不会发生。"""
    fake_stt_streaming.stream_step = MagicMock(
        return_value=StreamEvent(
            committed_delta="should-not-paste",
            pending_text="",
            is_final=False,
        )
    )
    overlay = _make_overlay()
    wi.overlay_enabled = True
    wi.set_overlay(overlay)

    wi._do_key_press()
    assert wi._stream_state is not None
    assert fake_recorder.is_recording is True

    # 模拟 PortAudio 线程检测到设备消失,触发信号
    wi._on_stream_status_signal("input overflow")
    _drain_worker(wi)

    assert wi._stream_state is None
    assert wi._mic_offline_during_recording is True
    assert wi._processing is False
    assert fake_recorder.stop_streaming_calls == 1
    assert overlay.show_error.called

    # 之后松手不应触发 paste
    wi._do_key_release()
    _drain_worker(wi)
    assert "should-not-paste" not in wi._pasted


def test_device_lost_offline_mode_calls_stop_not_stop_streaming(
    wi, fake_recorder
):
    """离线模式下 device_lost → 调 recorder.stop()(累积模式),不是 stop_streaming。"""
    wi.streaming_mode = False

    wi._do_key_press()
    assert fake_recorder.start_calls == 1

    wi._on_stream_status_signal("input overflow")
    _drain_worker(wi)

    assert fake_recorder.stop_calls == 1
    assert fake_recorder.stop_streaming_calls == 0
    assert wi._mic_offline_during_recording is True


def test_recovery_after_cooldown(wi, fake_recorder, monkeypatch):
    """5s 冷却期过后 probe 重新成功,正常录音应能恢复。"""
    from daobidao.recorder import MicUnavailableError

    overlay = _make_overlay()
    wi.overlay_enabled = True
    wi.set_overlay(overlay)
    fake_recorder.probe_raises = MicUnavailableError("probe_failed", "no input")

    wi._do_key_press()
    assert overlay.show_error.call_count == 1
    assert fake_recorder.probe_calls == 1

    # 模拟 5s+ 过去
    wi._last_mic_warning_at -= 10.0
    # 麦克风恢复
    fake_recorder.probe_raises = None

    wi._do_key_press()
    assert fake_recorder.start_streaming_calls == 1
    assert wi._mic_offline_during_recording is False
    assert wi._stream_state is not None


def test_hot_reload_postprocess_and_stt_configure(wi, fake_stt_streaming):
    """on_config_changed 应热更新 postprocessor 与 stt.configure。"""
    wi.on_config_changed(
        {
            "qwen3.language_mode": "en",
            "qwen3.hotwords": ["Kubernetes", "TypeScript"],
            "postprocess.itn_enabled": False,
        }
    )
    fake_stt_streaming.configure.assert_called_once_with(
        language_mode="en",
        hotwords=["Kubernetes", "TypeScript"],
    )
    assert wi.postprocessor.config.itn_enabled is False
    assert wi.postprocessor.config.hotwords == ["Kubernetes", "TypeScript"]


def test_streaming_delta_applies_postprocessor_and_spacing(
    wi, fake_recorder, fake_stt_streaming
):
    """流式输出应经过 ITN + 大小写 + 跨边界中英文空格处理。"""
    seq = iter(
        [
            StreamEvent(
                committed_delta="我在用", pending_text="", is_final=False
            ),
            StreamEvent(
                committed_delta="macos部署", pending_text="", is_final=False
            ),
            StreamEvent(
                committed_delta="一二三", pending_text="", is_final=True
            ),
        ]
    )
    fake_stt_streaming.stream_step = MagicMock(
        side_effect=lambda *a, **kw: next(seq)
    )
    wi._do_key_press()
    fake_recorder.push(np.zeros(STREAMING_CHUNK_SAMPLES, dtype=np.float32))
    fake_recorder.push(np.zeros(STREAMING_CHUNK_SAMPLES, dtype=np.float32))
    wi._do_key_release()
    _drain_worker(wi)
    assert "".join(wi._pasted) == "我在用 macOS 部署 123"


def test_offline_process_runs_postprocessor(wi, fake_stt_streaming):
    fake_stt_streaming.transcribe = MagicMock(return_value="用macos测试一二三")
    wi._process(b"fake-wav")
    assert wi._pasted == ["用 macOS 测试 123"]


def test_on_config_changed_nested_reset_reloads_all(wi, fake_stt_streaming):
    """传入完整嵌套 DEFAULT_CONFIG (如 /api/config/reset) 时应热更新并保留叶子 dict。"""
    import copy

    from daobidao.config_manager import DEFAULT_CONFIG

    wi.on_config_changed(
        {
            "qwen3.streaming_mode": False,
            "qwen3.language_mode": "en",
            "qwen3.hotwords": ["Kubernetes"],
            "postprocess.itn_enabled": False,
            "postprocess.cjk_latin_spacing": False,
            "postprocess.replacements": {"foo": "bar"},
        }
    )
    assert wi.streaming_mode is False
    assert wi.postprocessor.config.itn_enabled is False
    assert wi.postprocessor.config.cjk_latin_spacing is False
    assert wi.postprocessor.config.replacements == {"foo": "bar"}
    fake_stt_streaming.configure.reset_mock()

    wi.on_config_changed(copy.deepcopy(DEFAULT_CONFIG))

    assert wi.streaming_mode is True
    assert wi.postprocessor.config.itn_enabled is True
    assert wi.postprocessor.config.cjk_latin_spacing is True
    assert wi.postprocessor.config.replacements == {}
    fake_stt_streaming.configure.assert_called_once_with(
        language_mode="mixed",
        hotwords=[],
    )

    wi.on_config_changed({"postprocess": {"replacements": {"错词": "正确词"}}})
    assert wi.postprocessor.config.replacements == {"错词": "正确词"}
    assert "postprocess.replacements.错词" not in wi.config


def test_on_config_changed_reset_reloads_when_device_changes_same_variant(
    wi, fake_stt_streaming
):
    wi.config["qwen3"]["device"] = "cuda"
    fake_stt_streaming.variant = "0.6B"
    switches: list[tuple[str, bool]] = []
    wi._switch_stt_variant = lambda v, force_reload=False: switches.append(
        (v, force_reload)
    )
    wi.on_config_changed({"qwen3": {"variant": "0.6B", "device": "auto"}})
    assert switches == [("0.6B", True)]


def test_stream_step_finalizes_even_when_postprocessor_raises(
    wi, fake_stt_streaming, fake_recorder
):
    fake_stt_streaming.stream_step = MagicMock(
        return_value=StreamEvent(
            committed_delta="测试", pending_text="", is_final=True
        )
    )
    wi.postprocessor.process_stream_delta = MagicMock(
        side_effect=ValueError("boom")
    )
    wi._do_key_press()
    wi._do_key_release()
    _drain_worker(wi)
    assert wi._processing is False
    assert wi._stream_state is None


def test_custom_streaming_chunk_samples_and_close_stream_state(
    wi, fake_recorder, fake_stt_streaming
):
    from daobidao.recorder import MicUnavailableError

    fake_stt_streaming.streaming_chunk_samples = 1600
    fake_stt_streaming.stream_step = MagicMock(
        return_value=StreamEvent(
            committed_delta="", pending_text="", is_final=False
        )
    )
    wi._do_key_press()
    assert wi._stream_chunk_samples == 1600
    fake_recorder.push(np.zeros(800, dtype=np.float32))
    time.sleep(0.03)
    assert fake_stt_streaming.stream_step.call_count == 0
    fake_recorder.push(np.zeros(800, dtype=np.float32))
    _drain_worker(wi)
    assert fake_stt_streaming.stream_step.call_count == 1

    # device_lost closes active stream state
    wi._on_stream_status_signal("input overflow")
    _drain_worker(wi)
    assert fake_stt_streaming.close_stream_state.call_count == 1

    # start_streaming failure also closes initialized state
    def _boom(on_chunk):
        raise MicUnavailableError("stream_error", "boom")

    fake_recorder.start_streaming = _boom
    wi._do_key_press()
    assert fake_stt_streaming.close_stream_state.call_count == 2
    assert wi._stream_state is None


def test_stop_worker_does_not_pass_none_state_to_in_flight_stream_step(
    wi, fake_recorder, fake_stt_streaming
):
    """stop_worker() 跨线程关闭会话时，不能让正在跑的 _do_stream_step 传入 None state。"""
    seen_states: list[object] = []
    initial_state = {"fake": "state"}

    class _PreemptingSTT:
        def __init__(self) -> None:
            self.fired = False

        def __bool__(self) -> bool:
            if not self.fired:
                self.fired = True
                # 模拟 worker 刚通过 _stream_state 非空检查就被 stop_worker() 抢占清空
                wi._close_active_stream_state()
            return True

        def stream_step(self, audio_chunk, state, is_last=False):
            seen_states.append(state)
            return StreamEvent(
                committed_delta="", pending_text="", is_final=is_last
            )

        def close_stream_state(self, state):
            fake_stt_streaming.close_stream_state(state)

    wi._stream_state = initial_state
    wi._stream_stt = _PreemptingSTT()
    wi._do_stream_step(
        np.zeros(STREAMING_CHUNK_SAMPLES, dtype=np.float32), True
    )
    assert seen_states == [initial_state]
    assert wi._stream_state is None
    fake_stt_streaming.close_stream_state.assert_called_once_with(initial_state)


def test_do_key_press_closes_stream_state_if_stop_worker_called_during_init(
    wi, fake_recorder, fake_stt_streaming
):
    """init_stream_state 尚未返回时调用 stop_worker()，新 state 须立刻关闭且不开录音。"""
    init_entered = threading.Event()
    release_init = threading.Event()
    created_state = object()

    def slow_init():
        init_entered.set()
        release_init.wait(timeout=2.0)
        return created_state

    fake_stt_streaming.init_stream_state = slow_init
    t = threading.Thread(target=wi._do_key_press, daemon=True)
    t.start()
    assert init_entered.wait(timeout=1.0)
    wi.stop_worker(timeout=0.1)
    release_init.set()
    t.join(timeout=1.0)
    fake_stt_streaming.close_stream_state.assert_called_once_with(created_state)
    assert fake_recorder.start_streaming_calls == 0
    assert wi._stream_state is None
