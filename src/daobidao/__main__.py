#!/usr/bin/env python3
"""叨逼叨 (daobidao) - 语音输入工具

按住快捷键说话，松开后自动将语音识别结果输入到当前焦点窗口。
支持中英文混合输入，使用本地 Qwen3-ASR 模型(0.6B / 1.7B 可切换)。

用法:
    uv run daobidao                 # 使用默认配置
    uv run daobidao -k KEY_RIGHTALT  # 使用右Alt键
"""
# ruff: noqa: E402
# 本文件需要在 import 之间执行环境变量配置（GI_TYPELIB_PATH、
# PYTHONWARNINGS），因此整体豁免 E402。

import argparse
import contextlib
import copy
import os
import signal
import sys

# 抑制 tqdm/FunASR 的全局 lock 在退出时触发的
# multiprocessing.resource_tracker 泄漏警告。该警告由 resource_tracker
# 子进程发出，必须通过 PYTHONWARNINGS 环境变量让子进程继承过滤规则；
# 信号量由内核回收，不影响功能，仅为消除控制台噪音。
_RT_FILTER = "ignore:resource_tracker:UserWarning"
if _RT_FILTER not in os.environ.get("PYTHONWARNINGS", ""):
    _existing = os.environ.get("PYTHONWARNINGS", "")
    os.environ["PYTHONWARNINGS"] = (
        f"{_existing},{_RT_FILTER}" if _existing else _RT_FILTER
    )

# Linux: PyGObject 需要指定系统 typelib 路径
if sys.platform == "linux":
    if "GI_TYPELIB_PATH" not in os.environ:
        _typelib_dir = "/usr/lib/girepository-1.0"
        if os.path.isdir(_typelib_dir):
            os.environ["GI_TYPELIB_PATH"] = _typelib_dir

import atexit
import inspect
import queue
import subprocess
import threading
import time

import numpy as np

from daobidao.config_manager import DEFAULT_CONFIG, ConfigManager
from daobidao.hotkey import HotkeyListener
from daobidao.i18n import load_locales, set_language, t
from daobidao.input_method import type_text
from daobidao.logger import configure_logging, get_logger
from daobidao.postprocess import CasingDictManager, TextPostProcessor
from daobidao.recorder import AudioRecorder, MicUnavailableError
from daobidao.stt.base import (
    STREAMING_CHUNK_SAMPLES,
    StreamingKVOverflowError,
)
from daobidao.version import __commit__, __version__

logger = get_logger(__name__)

_CONFIG_SECTIONS = frozenset(
    {
        "qwen3",
        "cloud",
        "postprocess",
        "llm_polish",
        "sound",
        "overlay",
        "tray_status",
        "ui",
        "update",
        "audio",
    }
)


def _flatten_config_changes(changes: dict) -> dict:
    """把已知顶层配置节的嵌套 dict 展开一层为 'section.key'，保留叶子 dict。"""
    flat: dict = {}
    for k, v in changes.items():
        if k in _CONFIG_SECTIONS and isinstance(v, dict):
            for sub_k, sub_v in v.items():
                flat[f"{k}.{sub_k}"] = sub_v
        else:
            flat[k] = v
    return flat


def create_stt_engine(config: dict):
    """根据配置创建 STT 引擎。"""
    engine = config.get("engine", "qwen3")
    engine_config = dict(config.get(engine, {}) or {})
    if engine == "cloud":
        qw = config.get("qwen3", {}) or {}
        if "language_mode" not in engine_config and "language_mode" in qw:
            engine_config["language_mode"] = qw["language_mode"]
        if "hotwords" not in engine_config and "hotwords" in qw:
            engine_config["hotwords"] = qw["hotwords"]

    from daobidao.stt import create_stt

    return create_stt(engine, engine_config)


def play_sound(path: str) -> None:
    """播放提示音。"""
    if path and os.path.exists(path):
        cmd = ["afplay", path] if sys.platform == "darwin" else ["paplay", path]
        with contextlib.suppress(FileNotFoundError):
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def terminate_portaudio(timeout: float = 2.0) -> bool:
    """主动关闭 PortAudio，抢在 Python finalize 之前跑完。

    sounddevice 模块 import 时会 `atexit.register(_exit_handler)`，它在
    `Py_FinalizeEx` 阶段的主线程上调 `Pa_Terminate` → `AudioUnitStop`，
    在 macOS 上会跟 CoreAudio HAL IO 线程的 mutex 抢占，概率性死锁
    (docs/24-退出路径CoreAudio死锁修复/)。

    修法是在 shutdown 的可控上下文里：
    1. 先 unregister 默认 atexit，避免 finalize 阶段再跑一次撞锁
    2. 起 daemon 线程调 `_terminate()`，主线程 join(timeout) 兜底
    3. 超时返回 False，调用方应该改走 os._exit(0) 强退

    返回 True 表示 PortAudio 已干净关闭或本来就不需要（sounddevice
    没装），返回 False 表示需要强退。
    """
    try:
        import sounddevice as sd
    except ImportError:
        return True  # 没装 sounddevice, 本来就没 atexit 要清

    exit_handler = getattr(sd, "_exit_handler", None)
    if exit_handler is not None:
        with contextlib.suppress(Exception):
            atexit.unregister(exit_handler)

    terminate_fn = getattr(sd, "_terminate", None)
    if terminate_fn is None:
        logger.warning(
            "portaudio_terminate_missing",
            message="sounddevice._terminate 不存在,跳过主动清理",
        )
        return True  # atexit 已 unregister, 即使不 terminate 也不会死锁

    done = threading.Event()
    error: list[BaseException] = []

    def _run() -> None:
        try:
            terminate_fn()
        except BaseException as exc:
            error.append(exc)
        finally:
            done.set()

    thread = threading.Thread(
        target=_run, name="portaudio-terminate", daemon=True
    )
    thread.start()
    if not done.wait(timeout=timeout):
        logger.warning(
            "portaudio_terminate_timeout",
            timeout=timeout,
            message="PortAudio 终止超时,主线程将强退",
        )
        return False
    if error:
        logger.error(
            "portaudio_terminate_error",
            error=repr(error[0]),
            message="PortAudio 终止异常",
        )
        return False
    return True


class WhisperInput:
    """语音输入主控制器。"""

    def __init__(self, config: dict):
        self.config = config
        self.recorder = AudioRecorder(
            sample_rate=config.get("audio", {}).get("sample_rate", 16000),
            channels=config.get("audio", {}).get("channels", 1),
        )
        self.stt = create_stt_engine(config)
        self.sound_enabled = config.get("sound", {}).get("enabled", True)
        from daobidao.config_manager import _SOUND_SUFFIX

        sound = config.get("sound", {})
        self.sound_start = sound.get(f"start{_SOUND_SUFFIX}", "")
        self.sound_stop = sound.get(f"stop{_SOUND_SUFFIX}", "")
        self._processing = False
        self._status_callback = None
        self.tray_status_enabled = config.get("tray_status", {}).get(
            "enabled", True
        )
        self.overlay_enabled = config.get("overlay", {}).get("enabled", True)
        self._overlay = None

        # 单线程 worker：所有由热键触发的实际动作（录音 start/stop、提示音、
        # 浮窗状态切换）都在这里串行执行。
        # 为什么要隔离：macOS 下 pynput 的回调跑在 CGEventTap 线程里，在那里
        # 同步调 portaudio 的 AudioUnitStop 会跟 CoreAudio 自己的 HAL IO 线程
        # 抢 HAL mutex，概率性死锁（docs/22-热键回调死锁修复/）。
        self._event_queue: queue.Queue = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._worker_sentinel = object()

        # STT 热切换状态(设置页面改 variant 时在后台线程换模型)
        self._stt_switch_lock = threading.Lock()
        self._stt_switch_state: dict = {
            "switching": False,
            "target_variant": None,
            "error": None,
        }
        self._pending_engine: str | None = None
        self._on_engine_rollback = None

        # 模型下载管理(36 轮)— 设置页"模型管理"区域走它
        from daobidao.stt.qwen3._download_manager import DownloadManager

        self.download_manager = DownloadManager()

        # --- 流式识别(28 轮) ---
        # streaming_mode 是否开启;关的话走离线 transcribe()
        qwen3_cfg = config.get("qwen3", {})
        self.streaming_mode = qwen3_cfg.get("streaming_mode", True)
        # 文本后处理管道(ITN 数字转换 / 中英空格 / 大小写 / 替换词典 / 可选 LLM 润色)
        self.casing_dict_manager = CasingDictManager()
        self.postprocessor = TextPostProcessor.from_app_config(
            config,
            casing_manager=self.casing_dict_manager,
        )
        self._stream_emitted_text: str = ""
        # 一次按键 → 说话 → 松手周期的引擎私有状态与绑定的 STT 实例
        self._stream_lock = threading.Lock()
        self._stopping = False
        self._stream_state = None
        self._stream_stt = None
        # PortAudio 线程回调的 float32 chunk 累积器;阈值由当前 STT 引擎决定
        self._stream_audio_buffer: list[np.ndarray] = []
        self._stream_audio_samples = 0
        self._stream_chunk_samples = STREAMING_CHUNK_SAMPLES
        self._stream_buffer_lock = threading.Lock()

        # --- 32 轮:麦克风离线检测 ---
        # 5s 去抖:同一时段内连续 probe 失败 / device_lost 信号只弹一次
        self._last_mic_warning_at: float = 0.0
        self._mic_warning_cooldown_s: float = 5.0
        # 一次 press → release 周期内,标记本次录音是否已被判离线;_do_key_release
        # 看到这个 flag 直接早退,不走 stop / paste 路径。
        self._mic_offline_during_recording: bool = False
        # 让 recorder 在 PortAudio 线程检测到设备消失时把信号 enqueue 给我们
        self.recorder.set_stream_status_callback(self._on_stream_status_signal)

    def set_status_callback(self, callback) -> None:
        """设置状态变化回调 (status: str) -> None。"""
        self._status_callback = callback

    def set_overlay(self, overlay) -> None:
        """设置录音浮窗实例。"""
        self._overlay = overlay

    def set_engine_rollback_callback(self, callback) -> None:
        """注册引擎切换失败时的持久化回滚回调 ``(failed, prev) -> None``。"""
        self._on_engine_rollback = callback

    def _notify_status(self, status: str) -> None:
        """通知状态变化。"""
        if self.tray_status_enabled and self._status_callback:
            self._status_callback(status)
        if self._overlay:
            if status == "recording" and self.overlay_enabled:
                self._overlay.show()
            elif status == "processing" and self.overlay_enabled:
                self._overlay.update(t("main.processing"))
            elif status == "ready":
                self._overlay.hide()

    def on_key_press(self) -> None:
        """热键按下回调。由 HotkeyListener 直接在系统回调线程里调用，
        必须立刻返回 —— 实际动作扔给 worker 串行执行。"""
        self._event_queue.put(self._do_key_press)

    def on_key_release(self) -> None:
        """热键释放回调，同 on_key_press。"""
        self._event_queue.put(self._do_key_release)

    def _should_stream(self) -> bool:
        """本次按键是否走流式路径。

        条件:用户开了流式 toggle 并且当前 STT 引擎声明支持流式。任一不满足
        就回落到离线 transcribe()。

        用 ``is True`` 严格检查 supports_streaming,而不是 truthy 判断 —— 这样
        MagicMock 的自动属性(返回 MagicMock 对象,truthy)不会被误判成"支持",
        现有 MagicMock-based worker 测试就能正常 fallback 到离线路径。
        """
        return (
            self.streaming_mode
            and getattr(self.stt, "supports_streaming", False) is True
        )

    def _do_key_press(self) -> None:
        """热键按下的真正处理 - 开始录音。"""
        if self._processing:
            return

        # 32 轮:录音前先 probe 默认输入设备。失败直接弹"麦克风离线"提示并
        # 标记 _mic_offline_during_recording,_do_key_release 看到会早退。
        try:
            self.recorder.probe()
        except MicUnavailableError as exc:
            self._show_mic_offline_warning(exc.reason, exc.detail)
            return

        # 新一轮 session 重置离线标记
        self._mic_offline_during_recording = False

        logger.info("recording_start", message=t("main.recording_start"))
        self._notify_status("recording")
        # 连接音量回调到浮窗
        if self._overlay and self.overlay_enabled:
            self.recorder.on_level = self._overlay.set_level
        if self.sound_enabled:
            play_sound(self.sound_start)

        if self._should_stream():
            # 流式路径:init state,开启流式录音,由 on_chunk 驱动
            stream_stt = self.stt
            try:
                init_fn = stream_stt.init_stream_state
                init_params = inspect.signature(init_fn).parameters
                init_kwargs: dict = {}
                repl_keys = tuple(self.postprocessor.config.replacements.keys())
                if repl_keys and "replacement_keys" in init_params:
                    init_kwargs["replacement_keys"] = repl_keys
                if "sample_rate" in init_params:
                    init_kwargs["sample_rate"] = self.recorder.sample_rate
                new_state = init_fn(**init_kwargs)
                with self._stream_lock:
                    if self._stopping:
                        should_abort = True
                    else:
                        should_abort = False
                        self._stream_state = new_state
                        self._stream_stt = stream_stt
                if should_abort:
                    close_fn = getattr(stream_stt, "close_stream_state", None)
                    if callable(close_fn):
                        with contextlib.suppress(Exception):
                            close_fn(new_state)
                    return
                raw_chunk = getattr(
                    stream_stt,
                    "streaming_chunk_samples",
                    STREAMING_CHUNK_SAMPLES,
                )
                self._stream_chunk_samples = (
                    raw_chunk
                    if isinstance(raw_chunk, int)
                    and not isinstance(raw_chunk, bool)
                    and raw_chunk > 0
                    else STREAMING_CHUNK_SAMPLES
                )
            except Exception:
                logger.exception("stream_init_failed")
                with self._stream_lock:
                    self._stream_state = None
                    self._stream_stt = None
                # 回落:按离线路径录
                try:
                    self.recorder.start()
                except MicUnavailableError as exc:
                    self._show_mic_offline_warning(exc.reason, exc.detail)
                return
            self._reset_stream_accumulator()
            self._stream_emitted_text = ""
            try:
                self.recorder.start_streaming(on_chunk=self._on_stream_chunk)
            except MicUnavailableError as exc:
                # init_stream_state 已 set 但录音没起来 → 关闭并撤掉
                self._close_active_stream_state()
                self._show_mic_offline_warning(exc.reason, exc.detail)
        else:
            try:
                self.recorder.start()
            except MicUnavailableError as exc:
                self._show_mic_offline_warning(exc.reason, exc.detail)

    def _do_key_release(self) -> None:
        """热键释放的真正处理 - 停止录音并识别。"""
        # 32 轮:本次 session 已被判离线(probe 失败 / 中途断开),不走 paste,
        # 同时立刻 hide 错误浮窗(否则 2.5s 兜底太长,跟正常蓝色浮窗的
        # release → hide 行为不对齐)。
        if self._mic_offline_during_recording:
            self._mic_offline_during_recording = False
            if self._overlay and self.overlay_enabled:
                try:
                    self._overlay.hide()
                except Exception:
                    logger.exception("overlay_hide_failed")
            return
        if not self.recorder.is_recording:
            return
        logger.info("recording_stop", message=t("main.recording_stop"))
        self.recorder.on_level = None
        self._notify_status("processing")
        if self.sound_enabled:
            play_sound(self.sound_stop)

        if self._stream_state is not None:
            # 流式路径:停流 + enqueue 最终 flush(is_last=True)
            self.recorder.stop_streaming()
            remaining = self._take_stream_accumulator()
            self._processing = True
            self._event_queue.put(
                lambda chunk=remaining: self._do_stream_step(
                    chunk, is_last=True
                )
            )
            return

        # 离线路径(旧行为)
        wav_data = self.recorder.stop()
        if not wav_data:
            logger.warning("no_audio", message=t("main.no_audio"))
            return
        self._processing = True
        threading.Thread(
            target=self._process, args=(wav_data,), daemon=True
        ).start()

    # ------------------------------------------------------------------
    # 32 轮:麦克风离线检测路径
    # ------------------------------------------------------------------

    def _show_mic_offline_warning(
        self, reason: str, detail: str | None
    ) -> None:
        """统一的"麦克风离线"提示入口。worker 线程里跑。

        去抖只对 ``reason="device_lost"`` 生效(callback 被动触发,蓝牙抖动
        场景下可能 1s 多次,5s 内只弹一次防刷屏)。``probe_failed`` /
        ``stream_error`` 是用户主动按热键触发,**每次都要给反馈**——否则
        用户按下没浮窗、没声音、跟程序卡死区分不开。

        副作用:
        - 标记 ``_mic_offline_during_recording = True``,_do_key_release 早退
        - 浮窗调 ``show_error()``(2.5s 兜底自动 hide,松手时被 release 提前 hide)
        """
        # 任何一次告警都要让 release 早退
        self._mic_offline_during_recording = True
        if reason == "device_lost":
            now = time.monotonic()
            if now - self._last_mic_warning_at < self._mic_warning_cooldown_s:
                logger.debug(
                    "mic_offline_warning_suppressed",
                    reason=reason,
                    detail=detail,
                )
                return
            self._last_mic_warning_at = now
        logger.warning(
            "mic_offline",
            reason=reason,
            detail=detail,
            message=(
                t("main.mic_offline_title")
                + " · "
                + t("main.mic_offline_hint_settings")
            ),
        )
        if self._overlay and self.overlay_enabled:
            try:
                msg = (
                    t("main.mic_offline_title")
                    + " · "
                    + t("main.mic_offline_hint_settings")
                )
                self._overlay.show_error(msg)
            except Exception:
                logger.exception("overlay_show_error_failed")

    def _on_stream_status_signal(self, status_flag: str) -> None:
        """recorder 在 PortAudio 线程里调,只 enqueue 给 worker。lightweight。"""
        self._event_queue.put(
            lambda flag=status_flag: self._handle_device_lost(flag)
        )

    def _handle_device_lost(self, status_flag: str) -> None:
        """worker 线程里跑:录音中检测到设备消失,清状态 + 弹浮窗。

        即使被重复触发也无害 —— 强 stop 在 recorder 层有 is_recording 守卫,
        warning 自身有 5s 去抖。
        """
        # 强行 stop 当前 stream(stop_*_with_timeout 内置 0.5s 超时兜底)
        try:
            if self._stream_state is not None:
                self.recorder.stop_streaming()
            elif self.recorder.is_recording:
                # 累积模式:stop() 会读 _frames 拼 WAV,我们不需要那段音频,
                # 直接调即可,返回值丢弃。
                self.recorder.stop()
        except Exception:
            logger.exception("recorder_stop_after_device_lost_failed")
        # 流式状态清理(_finalize_stream_session 也做这事,但这里走的是
        # device_lost 短路路径,不能等 release 来 finalize)
        self._close_active_stream_state()
        self._reset_stream_accumulator()
        self._processing = False
        # 浮窗错误态 + 日志归因
        self._show_mic_offline_warning("device_lost", status_flag)

    # ------------------------------------------------------------------
    # 流式 chunk 通路
    # ------------------------------------------------------------------

    def _reset_stream_accumulator(self) -> None:
        with self._stream_buffer_lock:
            self._stream_audio_buffer.clear()
            self._stream_audio_samples = 0

    def _take_stream_accumulator(self) -> np.ndarray:
        """把 accumulator 里的全部音频取出来并清空 buffer。"""
        with self._stream_buffer_lock:
            if not self._stream_audio_buffer:
                return np.zeros(0, dtype=np.float32)
            chunk = np.concatenate(self._stream_audio_buffer)
            self._stream_audio_buffer.clear()
            self._stream_audio_samples = 0
        return chunk

    def _on_stream_chunk(self, audio_chunk: np.ndarray) -> None:
        """PortAudio 线程回调。必须 lightweight:累积到 ~2s 就 enqueue 到 worker。"""
        swap_out: np.ndarray | None = None
        with self._stream_buffer_lock:
            if not self._recording_streaming():
                return
            self._stream_audio_buffer.append(audio_chunk)
            self._stream_audio_samples += audio_chunk.size

            if self._stream_audio_samples >= self._stream_chunk_samples:
                swap_out = np.concatenate(self._stream_audio_buffer)
                self._stream_audio_buffer.clear()
                self._stream_audio_samples = 0

        if swap_out is not None:
            self._event_queue.put(
                lambda chunk=swap_out: self._do_stream_step(
                    chunk, is_last=False
                )
            )

    def _recording_streaming(self) -> bool:
        """辅助判断:是否在流式录音中(跟 recorder.is_recording 相关,但在
        流式专用路径里还要求 _stream_state 非 None)。"""
        return self._stream_state is not None and self.recorder.is_recording

    def _do_stream_step(self, audio_chunk: np.ndarray, is_last: bool) -> None:
        """Worker 线程里跑一次 stream_step,把 committed_delta 粘贴到焦点。"""
        with self._stream_lock:
            state = self._stream_state
            stream_stt = self._stream_stt
        if state is None:
            # 正常结束或 race:final flush 已处理过
            if is_last:
                self._finalize_stream_session()
            return

        try:
            active_stt = stream_stt or self.stt
            evt = active_stt.stream_step(audio_chunk, state, is_last=is_last)
        except StreamingKVOverflowError:
            # 35 轮加了滑窗,理论上永不触发。真触发了说明阈值算错或滑窗有
            # off-by-one,优雅 finalize 比丢 chunk 强。不调坏掉的 overlay。
            logger.warning("stream_kv_overflow_unexpected")
            self._finalize_stream_session()
            return
        except Exception:
            logger.exception("stream_step_failed")
            if is_last:
                self._finalize_stream_session()
            return

        if evt.committed_delta:
            try:
                formatted_delta = self.postprocessor.process_stream_delta(
                    self._stream_emitted_text,
                    evt.committed_delta,
                    is_final=evt.is_final,
                )
                if formatted_delta:
                    self._stream_emitted_text += formatted_delta
                    logger.info(
                        "streaming_commit",
                        delta=formatted_delta,
                        is_final=evt.is_final,
                    )
                    type_text(formatted_delta)
            except Exception:
                logger.exception("streaming_postprocess_or_paste_failed")

        if evt.is_final:
            self._finalize_stream_session()

    def _close_active_stream_state(self) -> None:
        """释放当前活跃流式会话资源(幂等)。"""
        with self._stream_lock:
            state = self._stream_state
            stream_stt = self._stream_stt
            self._stream_state = None
            self._stream_stt = None
        if state is None:
            return
        active_stt = stream_stt if stream_stt is not None else self.stt
        close_fn = getattr(active_stt, "close_stream_state", None)
        if callable(close_fn):
            try:
                close_fn(state)
            except Exception:
                logger.warning("stream_close_failed", exc_info=True)

    def _finalize_stream_session(self) -> None:
        """流式 session 结束:清状态 + 恢复浮窗 ready。"""
        self._close_active_stream_state()
        self._reset_stream_accumulator()
        self._stream_emitted_text = ""
        self._processing = False
        self._notify_status("ready")

    def _worker_loop(self) -> None:
        while True:
            item = self._event_queue.get()
            if item is self._worker_sentinel:
                return
            try:
                item()
            except Exception:
                logger.exception("event_worker_error")

    def start_worker(self) -> None:
        """启动事件 worker 线程。"""
        if self._worker_thread is not None:
            return
        with self._stream_lock:
            self._stopping = False
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="daobidao-event-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def stop_worker(self, timeout: float = 2.0) -> None:
        """通知 worker 退出并等待结束。"""
        with self._stream_lock:
            self._stopping = True
        if self._worker_thread is None:
            self._close_active_stream_state()
            return
        self._event_queue.put(self._worker_sentinel)
        self._worker_thread.join(timeout=timeout)
        self._worker_thread = None
        self._close_active_stream_state()

    def _current_engine(self) -> str:
        """返回当前活跃 STT 实例的引擎名（严格匹配，避免 MagicMock 误判）。"""
        return (
            "cloud"
            if getattr(self.stt, "engine_name", None) == "cloud"
            else "qwen3"
        )

    def _process(self, wav_data: bytes) -> None:
        """处理识别和输入（在后台线程中运行）。"""
        try:
            raw_text = self.stt.transcribe(wav_data)
            text = self.postprocessor.process(raw_text, allow_llm=True)
            if text:
                logger.info(
                    "transcription_complete",
                    message=t("main.result", text=text),
                    text_length=len(text),
                )
                type_text(text)
            else:
                logger.warning("no_text_recognized", message=t("main.no_text"))
        except Exception as exc:
            logger.exception(
                "recognize_failed",
                message=t("main.recognize_fail", error=str(exc)),
            )
        finally:
            self._processing = False
            self._notify_status("ready")

    def _apply_config_update(self, key: str, value) -> None:
        parts = key.split(".")
        target = self.config
        for p in parts[:-1]:
            if p not in target or not isinstance(target[p], dict):
                target[p] = {}
            target = target[p]
        target[parts[-1]] = value

    def _apply_active_stt_configure(
        self,
        active_stt,
        active_engine: str,
        flat: dict,
        cloud_cfg: dict,
        qw_cfg: dict,
    ) -> None:
        """按活跃实例的真实引擎类型调用 configure()，避免跨引擎参数错配。"""
        cfg_fn = getattr(active_stt, "configure", None)
        if not callable(cfg_fn):
            return
        if active_engine == "cloud":
            if any(
                k.startswith("cloud.")
                or k in ("qwen3.language_mode", "qwen3.hotwords")
                for k in flat
            ):
                cfg_fn(
                    base_url=cloud_cfg.get("base_url"),
                    api_key=cloud_cfg.get("api_key"),
                    model=cloud_cfg.get("model"),
                    timeout_s=cloud_cfg.get("timeout_s"),
                    language_mode=qw_cfg.get("language_mode"),
                    hotwords=qw_cfg.get("hotwords"),
                )
        elif "qwen3.language_mode" in flat or "qwen3.hotwords" in flat:
            cfg_fn(
                language_mode=qw_cfg.get("language_mode"),
                hotwords=qw_cfg.get("hotwords"),
            )

    def on_config_changed(self, changes: dict) -> None:
        """设置页面保存后回调，即时更新可热更新的配置。"""
        flat = _flatten_config_changes(changes)
        with self._stt_switch_lock:
            old_engine = self._current_engine()
            old_device = self.config.get("qwen3", {}).get("device", "auto")
            for k, v in flat.items():
                if isinstance(k, str) and "." in k:
                    self._apply_config_update(k, v)
                elif isinstance(k, str):
                    self.config[k] = v
            target_engine = self.config.get("engine", "qwen3")
            cloud_cfg = dict(self.config.get("cloud", {}) or {})
            qw_cfg = dict(self.config.get("qwen3", {}) or {})
            active_stt = self.stt
        if "sound.enabled" in flat:
            self.sound_enabled = flat["sound.enabled"]
            key = "main.sound_on" if self.sound_enabled else "main.sound_off"
            logger.info(
                "config_toggle",
                setting="sound",
                enabled=self.sound_enabled,
                message=t(key),
            )
        if "overlay.enabled" in flat:
            self.overlay_enabled = flat["overlay.enabled"]
            key = (
                "main.overlay_on"
                if self.overlay_enabled
                else "main.overlay_off"
            )
            logger.info(
                "config_toggle",
                setting="overlay",
                enabled=self.overlay_enabled,
                message=t(key),
            )
        if "tray_status.enabled" in flat:
            self.tray_status_enabled = flat["tray_status.enabled"]
            key = (
                "main.tray_on" if self.tray_status_enabled else "main.tray_off"
            )
            logger.info(
                "config_toggle",
                setting="tray_status",
                enabled=self.tray_status_enabled,
                message=t(key),
            )
        if "ui.language" in flat:
            set_language(flat["ui.language"])

        engine_changed = "engine" in flat and target_engine != old_engine
        if engine_changed:
            self._switch_stt_engine(target_engine, pending_flat=flat)
        elif old_engine == "cloud":
            self._apply_active_stt_configure(
                active_stt, "cloud", flat, cloud_cfg, qw_cfg
            )
        else:
            if "qwen3.variant" in flat or "qwen3.device" in flat:
                target_variant = flat.get(
                    "qwen3.variant",
                    qw_cfg.get("variant", "0.6B"),
                )
                device_changed = (
                    "qwen3.device" in flat
                    and flat["qwen3.device"] != old_device
                )
                force_reload = "qwen3.device" in flat and (
                    device_changed or "qwen3.variant" not in flat
                )
                self._switch_stt_variant(
                    target_variant, force_reload=force_reload
                )
            self._apply_active_stt_configure(
                active_stt, "qwen3", flat, cloud_cfg, qw_cfg
            )

        if any(
            k == "qwen3.hotwords"
            or k.startswith(("postprocess.", "llm_polish."))
            for k in flat
        ):
            self.postprocessor = TextPostProcessor.from_app_config(
                self.config,
                casing_manager=self.casing_dict_manager,
            )
        if "qwen3.streaming_mode" in flat:
            # 只改标志位,下次按键生效(按住录音中不中断切模式)
            self.streaming_mode = flat["qwen3.streaming_mode"]
            key = (
                "main.streaming_on"
                if self.streaming_mode
                else "main.streaming_off"
            )
            logger.info(
                "config_toggle",
                setting="streaming_mode",
                enabled=self.streaming_mode,
                message=t(key),
            )

    def preload_model(self) -> bool:
        """预加载模型(让首次按热键时不要卡在加载)。

        **load() 本身就是"下过没有"的权威**:命中缓存就秒回,没下就下载
        (下得久会有 ``qwen3_download_slow`` 提示打到终端)。所以这里不做
        任何前置的缓存判断 —— 37 轮之前那套自己算 modelscope 缓存落点的
        判断在 modelscope 1.40 上恒判"未下载",见
        ``DownloadManager.set_cache_root`` 的注释。

        配置的 variant load 不起来(网络断、repo 改了)且它不是 0.6B →
        回退 0.6B 再试一次(更小、更可能已在本地),**不改持久化配置**。
        都失败 → 返 False 跳过 preload,让用户进设置页处理。
        """
        if self._current_engine() == "cloud":
            logger.info("model_preload_start", message=t("main.preload"))
            try:
                self.stt.load()
            except Exception as exc:
                logger.warning(
                    "preload_failed",
                    engine="cloud",
                    error=repr(exc),
                    message=f"Cloud ASR load failed: {exc}",
                )
                self._notify_status("ready")
                return False
            self._notify_status("ready")
            return True

        local_stt = self.stt
        configured = getattr(local_stt, "variant", None)
        logger.info("model_preload_start", message=t("main.preload"))
        try:
            # 占住下载槽位:load() 没命中缓存时自己会下,期间设置页点「下载」
            # 会被挡成 busy,避免两份 snapshot_download 并发写同一 cache。
            with self.download_manager.loading(configured):
                local_stt.load()
        except Exception as exc:
            logger.warning(
                "preload_failed",
                variant=configured,
                error=repr(exc),
                message=t("main.preload_failed", variant=configured or "?"),
            )
            if configured == "0.6B" or not self._fallback_to_0_6b():
                self._notify_status("ready")
                return False
        else:
            self.download_manager.set_cache_root(
                getattr(local_stt, "cache_root", None)
            )
        self._notify_status("ready")
        return True

    def _fallback_to_0_6b(self) -> bool:
        """配置的 variant load 失败后,拿 0.6B 再试一次。成功才换 self.stt。"""
        with self._stt_switch_lock:
            if (
                self._current_engine() == "cloud"
                or self.config.get("engine", "qwen3") == "cloud"
            ):
                return False
            qw = dict(self.config.get("qwen3", {}) or {})

        from daobidao.stt.qwen3 import Qwen3ASRSTT

        fallback = Qwen3ASRSTT(variant="0.6B")
        cfg_fn = getattr(fallback, "configure", None)
        if callable(cfg_fn):
            cfg_fn(
                language_mode=qw.get("language_mode", "mixed"),
                hotwords=qw.get("hotwords", []),
            )
        if "device" in qw:
            fallback.device = qw["device"]
        try:
            with self.download_manager.loading("0.6B"):
                fallback.load()
        except Exception:
            logger.exception(
                "preload_fallback_failed",
                message=t("main.preload_all_failed"),
            )
            return False
        self.download_manager.set_cache_root(
            getattr(fallback, "cache_root", None)
        )
        with self._stt_switch_lock:
            if (
                self._current_engine() == "cloud"
                or self.config.get("engine", "qwen3") == "cloud"
            ):
                return False
            latest_qw = self.config.get("qwen3", {})
            if callable(cfg_fn):
                cfg_fn(
                    language_mode=latest_qw.get("language_mode", "mixed"),
                    hotwords=latest_qw.get("hotwords", []),
                )
            self.stt = fallback
        logger.info(
            "preload_fallback_to_0_6b", message=t("main.preload_fallback")
        )
        return True

    # ------------------------------------------------------------------
    # STT 热切换(设置页面"识别模型"下拉触发)
    # ------------------------------------------------------------------

    def stt_switch_status(self) -> dict:
        """返回当前切换状态的浅拷贝,供 settings_server 查询。"""
        with self._stt_switch_lock:
            return dict(self._stt_switch_state)

    def _switch_stt_engine(
        self,
        new_engine: str,
        *,
        pending_flat: dict | None = None,
    ) -> None:
        """在后台线程切换 STT 引擎(qwen3 <-> cloud),完成后原子替换 self.stt。"""
        configure_now = None
        with self._stt_switch_lock:
            current_engine = self._current_engine()
            target_variant = (
                "cloud"
                if new_engine == "cloud"
                else self.config.get("qwen3", {}).get("variant", "0.6B")
            )
            if self._stt_switch_state["switching"]:
                self.config["engine"] = self._pending_engine or current_engine
                logger.warning(
                    "stt_switch_already_in_progress",
                    target=self._stt_switch_state["target_variant"],
                )
                return
            if new_engine == current_engine:
                if pending_flat:
                    configure_now = (
                        self.stt,
                        current_engine,
                        dict(self.config.get("cloud", {}) or {}),
                        dict(self.config.get("qwen3", {}) or {}),
                    )
                else:
                    return
            else:
                rollback_engine = current_engine
                self._pending_engine = new_engine
                self._stt_switch_state.update(
                    switching=True,
                    target_variant=target_variant,
                    error=None,
                )

        if configure_now is not None:
            active_stt, active_eng, c_cfg, q_cfg = configure_now
            self._apply_active_stt_configure(
                active_stt, active_eng, pending_flat or {}, c_cfg, q_cfg
            )
            return

        logger.info(
            "stt_engine_switch_start",
            from_engine=rollback_engine,
            to_engine=new_engine,
        )

        def _worker() -> None:
            import gc

            try:
                if new_engine == "cloud":
                    with self._stt_switch_lock:
                        cfg_snap = {
                            **self.config,
                            "engine": "cloud",
                            "cloud": dict(self.config.get("cloud", {}) or {}),
                            "qwen3": dict(self.config.get("qwen3", {}) or {}),
                        }
                    new_stt = create_stt_engine(cfg_snap)
                    new_stt.load()
                    with self._stt_switch_lock:
                        latest_cloud = dict(self.config.get("cloud", {}) or {})
                        latest_qw = dict(self.config.get("qwen3", {}) or {})
                        cfg_fn = getattr(new_stt, "configure", None)
                        if callable(cfg_fn):
                            cfg_fn(
                                base_url=latest_cloud.get("base_url"),
                                api_key=latest_cloud.get("api_key"),
                                model=latest_cloud.get("model"),
                                timeout_s=latest_cloud.get("timeout_s"),
                                language_mode=latest_qw.get(
                                    "language_mode", "mixed"
                                ),
                                hotwords=latest_qw.get("hotwords", []),
                            )
                        old_stt = self.stt
                        self.stt = new_stt
                        self._pending_engine = None
                        self._stt_switch_state.update(
                            switching=False,
                            target_variant=None,
                            error=None,
                        )
                    del old_stt
                    gc.collect()
                elif new_engine == "qwen3":
                    from daobidao.stt.qwen3 import Qwen3ASRSTT

                    with self._stt_switch_lock:
                        qw = dict(self.config.get("qwen3", {}) or {})
                    new_stt = Qwen3ASRSTT(variant=target_variant)
                    cfg_fn = getattr(new_stt, "configure", None)
                    if callable(cfg_fn):
                        cfg_fn(
                            language_mode=qw.get("language_mode", "mixed"),
                            hotwords=qw.get("hotwords", []),
                        )
                    if "device" in qw:
                        new_stt.device = qw["device"]
                    with self.download_manager.loading(target_variant):
                        new_stt.load()
                    # 先写入 cache_root 再放开 switching=False，避免前端刷新误报未下载
                    self.download_manager.set_cache_root(
                        getattr(new_stt, "cache_root", None)
                    )
                    with self._stt_switch_lock:
                        latest_qw = dict(self.config.get("qwen3", {}) or {})
                        if callable(cfg_fn):
                            cfg_fn(
                                language_mode=latest_qw.get(
                                    "language_mode", "mixed"
                                ),
                                hotwords=latest_qw.get("hotwords", []),
                            )
                        old_stt = self.stt
                        self.stt = new_stt
                        self._pending_engine = None
                        self._stt_switch_state.update(
                            switching=False,
                            target_variant=None,
                            error=None,
                        )
                    del old_stt
                    gc.collect()
                else:
                    create_stt_engine({**self.config, "engine": new_engine})
                    raise ValueError(f"unsupported engine: {new_engine}")

                logger.info("stt_engine_switch_done", to_engine=new_engine)
            except Exception as exc:
                logger.exception(
                    "stt_engine_switch_failed", to_engine=new_engine
                )
                # 先完成持久化回滚再置 switching=False，避免前端 loadConfig()
                # 或 409 重试穿过锁窗看到尚未回滚的失败引擎。
                cb = self._on_engine_rollback
                if callable(cb):
                    try:
                        cb(new_engine, rollback_engine)
                    except Exception:
                        logger.exception("engine_rollback_callback_failed")
                with self._stt_switch_lock:
                    self._pending_engine = None
                    self.config["engine"] = rollback_engine
                    self._stt_switch_state.update(
                        switching=False,
                        target_variant=None,
                        error=str(exc),
                    )

        threading.Thread(target=_worker, name="stt-switch", daemon=True).start()

    def _switch_stt_variant(
        self, new_variant: str, *, force_reload: bool = False
    ) -> None:
        """在后台线程把 STT 切到新 variant,加载完成后原子替换 self.stt。

        并发约束:正在切换时再次请求会被忽略(UI 层也会禁用下拉阻止)。
        相同 variant(且非 force_reload):立刻返回,不做任何事。
        失败:旧 self.stt 保持不变,error 字段由 UI 轮询读到后提示用户。
        """
        current = getattr(self.stt, "variant", None)
        with self._stt_switch_lock:
            if self._stt_switch_state["switching"]:
                logger.warning(
                    "stt_switch_already_in_progress",
                    target=self._stt_switch_state["target_variant"],
                )
                return
            if current == new_variant and not force_reload:
                return
            self._stt_switch_state.update(
                switching=True,
                target_variant=new_variant,
                error=None,
            )

        logger.info(
            "stt_switch_start",
            from_variant=current,
            to_variant=new_variant,
        )

        def _worker() -> None:
            import gc

            from daobidao.stt.qwen3 import Qwen3ASRSTT

            try:
                qw = self.config.get("qwen3", {})
                new_stt = Qwen3ASRSTT(variant=new_variant)
                cfg_fn = getattr(new_stt, "configure", None)
                if callable(cfg_fn):
                    cfg_fn(
                        language_mode=qw.get("language_mode", "mixed"),
                        hotwords=qw.get("hotwords", []),
                    )
                if "device" in qw:
                    new_stt.device = qw["device"]
                with self.download_manager.loading(new_variant):
                    new_stt.load()
                with self._stt_switch_lock:
                    latest_qw = self.config.get("qwen3", {})
                    if callable(cfg_fn):
                        cfg_fn(
                            language_mode=latest_qw.get(
                                "language_mode", "mixed"
                            ),
                            hotwords=latest_qw.get("hotwords", []),
                        )
                    old_stt = self.stt
                    self.stt = new_stt
                    self._stt_switch_state.update(
                        switching=False,
                        target_variant=None,
                        error=None,
                    )
                del old_stt
                gc.collect()
                self.download_manager.set_cache_root(
                    getattr(new_stt, "cache_root", None)
                )
                logger.info("stt_switch_done", to_variant=new_variant)
            except Exception as exc:
                logger.exception("stt_switch_failed", to_variant=new_variant)
                with self._stt_switch_lock:
                    self._stt_switch_state.update(
                        switching=False,
                        target_variant=None,
                        error=str(exc),
                    )

        threading.Thread(target=_worker, name="stt-switch", daemon=True).start()


def _resolve_log_level(config_mgr: ConfigManager, *, verbose: bool) -> str:
    """决定 root logger 的级别。

    优先级:用户配置文件里**显式**写的 ``log_level`` > ``--verbose`` 隐含的
    DEBUG > 默认 INFO。

    为什么不能直接看 ``config.get("log_level")``:``ConfigManager.config``
    是 ``DEFAULT_CONFIG`` 深合并出来的视图,默认值 ``"INFO"`` 永远在,于是
    「用户没设」和「用户显式设成 INFO」长得一模一样。按那份视图判断,
    ``--verbose`` 永远升不到 DEBUG —— 这个分支写在代码里、也写进了文档,
    但从来没被执行过。要区分二者只能看用户文件本身,即 ``file_config``。

    「显式」的判定再加一条:文件里写的值**不能等于默认值**。因为
    ``assets/config.example.yaml`` 里就写着 ``log_level: INFO``,而首次启动
    会把那份 example 拷成用户配置 —— 只按「键在不在文件里」判断的话,首装
    用户的 ``--verbose`` 会静默失效;而设置页保存走的 ``_generate_yaml``
    根本不写 log_level,于是同一台机器会因为「用没用过设置页」得到两种行为。
    """
    explicit = config_mgr.file_config.get("log_level")
    if explicit and str(explicit) != str(DEFAULT_CONFIG["log_level"]):
        return str(explicit)
    return "DEBUG" if verbose else "INFO"


def _maybe_ensure_linux_desktop_entry() -> None:
    """Ensure Linux desktop entry and icon exist in installed mode."""
    from daobidao.config_manager import _find_project_root

    if _find_project_root() is not None:
        return

    from daobidao.backends.desktop_linux import ensure_desktop_entry

    try:
        ensure_desktop_entry()
    except OSError as exc:
        logger.warning("desktop_entry_install_failed", error=str(exc))


def main():
    # 先加载 i18n（argparse 之前需要用到翻译）
    load_locales()

    # 老 whisper-input 用户的本地数据 best-effort 搬运,幂等(用 marker 文件)。
    # 必须在 ConfigManager / configure_logging 触达任何路径之前完成,否则
    # 新路径会被先创建,后面的 _move_dir 检查到"目标已存在"就拒绝迁移。
    with contextlib.suppress(Exception):
        from daobidao._legacy_migration import migrate_once

        migrate_once()

    # logger 尽早初始化:配置文件还没加载,先用默认 INFO。
    # 配置读入后会再次调用 configure_logging(config["log_level"]) 生效(幂等)。
    configure_logging("INFO")

    # 先用默认配置解析命令行（获取 -c 指定的配置文件路径）
    parser = argparse.ArgumentParser(description=t("cli.description"))
    _commit_suffix = f" (commit {__commit__[:7]})" if __commit__ else ""
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"daobidao {__version__}{_commit_suffix}",
    )
    parser.add_argument("-c", "--config", help=t("cli.config_help"))
    parser.add_argument("-k", "--hotkey", help=t("cli.hotkey_help"))
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help=t("cli.no_tray_help"),
    )
    parser.add_argument(
        "--no-preload",
        action="store_true",
        help=t("cli.no_preload_help"),
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help=t("cli.init_help"),
    )
    parser.add_argument(
        "--allow-multiple",
        action="store_true",
        help=t("cli.allow_multiple_help"),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help=t("cli.verbose_help"),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help=t("cli.quiet_help"),
    )
    if sys.platform == "darwin":
        parser.add_argument(
            "--uninstall",
            action="store_true",
            help=t("cli.uninstall_help"),
        )
    args = parser.parse_args()

    # CLI 的 --verbose / --quiet 必须在任何分支之前生效:下面的 --init 分支
    # 读到配置之前就 return,不在这里重配的话 `--init --quiet` 仍会往终端打
    # 四条里程碑。configure_logging 幂等,读完配置后还会再调一次。
    # --verbose 在这一步就按 DEBUG 配 —— --init 路径没有第二次机会。
    configure_logging(
        "DEBUG" if args.verbose else "INFO",
        stderr=args.verbose,
        console=not args.quiet,
    )

    # --init: 一次性完成安装后初始化
    if args.init:
        logger.info("init_start", message=t("init.start"))

        # macOS: 安装 .app bundle; Linux: 安装桌面应用入口与图标
        if sys.platform == "darwin":
            from daobidao.backends.app_bundle_macos import (
                install_app_bundle,
            )

            install_app_bundle()
        elif sys.platform == "linux":
            from daobidao.backends.desktop_linux import install_desktop_entry

            install_desktop_entry()

        # 下载 STT 模型
        logger.info("init_download_model", message=t("init.download_model"))
        config_mgr = ConfigManager(args.config)
        stt = create_stt_engine(config_mgr.config)
        stt.load()
        logger.info("init_model_ready", message=t("init.model_ready"))

        logger.info("init_done", message=t("init.done"))
        return

    # macOS: 处理 --install-app 和 bundle 自动安装/重定向
    if sys.platform == "darwin":
        from daobidao.backends.app_bundle_macos import (
            BUNDLE_ENV_KEY,
            install_app_bundle,
            is_app_bundle_installed,
            is_app_bundle_outdated,
            launch_via_bundle,
            update_venv_path,
        )

        if getattr(args, "uninstall", False):
            from daobidao.backends.app_bundle_macos import (
                uninstall_cleanup,
            )

            uninstall_cleanup()
            return

        if not os.environ.get(BUNDLE_ENV_KEY):
            from daobidao.backends.app_bundle_macos import (
                _get_prebuilt_assets,
            )

            launcher_ref, _ = _get_prebuilt_assets()
            try:
                has_launcher = launcher_ref.is_file()
            except (AttributeError, FileNotFoundError, OSError):
                has_launcher = False

            if has_launcher:
                if not is_app_bundle_installed() or is_app_bundle_outdated():
                    # 首次运行或版本升级：安装/更新 .app bundle
                    install_app_bundle()
                # 每次都更新 venv 路径（适应 uv tool upgrade）
                update_venv_path()
                launch_via_bundle(sys.argv[1:])
            else:
                # Dev mode: 源码树里没有预编译 launcher 二进制(它在
                # .gitignore 里,只有 CI 构建 wheel 时才生成)。跳过 bundle
                # 安装 + relaunch,直接以 venv 进程跑 `daobidao`。代价是
                # macOS TCC 权限会归因到 Python interpreter 而不是
                # "Daobidao",但这是 dev mode 已有取舍,不是回归。
                logger.info(
                    "dev_mode_skip_bundle",
                    message=(
                        "macOS dev mode: 未找到预编译 launcher 二进制,"
                        "跳过 .app bundle 路径,直接以 venv 进程启动"
                    ),
                )
    elif sys.platform == "linux":
        _maybe_ensure_linux_desktop_entry()

    # 加载配置
    config_mgr = ConfigManager(args.config)
    config = config_mgr.config

    # 用户配置的 log_level 覆盖早期默认(idempotent re-configure)。
    # 默认走控制台通道(启动里程碑 + WARNING 以上);--verbose 换成完整
    # ConsoleRenderer 全量输出并把级别升到 DEBUG(配置文件显式写了
    # log_level 时以配置为准);--quiet 则终端全静默、只写文件。
    configure_logging(
        _resolve_log_level(config_mgr, verbose=args.verbose),
        stderr=args.verbose,
        console=not args.quiet,
    )

    # 从配置更新语言（覆盖默认值）
    set_language(config.get("ui", {}).get("language", "zh"))

    # 命令行参数覆盖配置
    from daobidao.config_manager import HOTKEY_CONFIG_KEY

    if args.hotkey:
        config[HOTKEY_CONFIG_KEY] = args.hotkey

    hotkey = config.get(HOTKEY_CONFIG_KEY, "KEY_RIGHTCTRL")
    engine = config.get("engine", "qwen3")

    logger.info(
        "startup_banner",
        engine=engine,
        hotkey=hotkey,
        message=t("main.banner"),
    )

    # macOS: 启动前检查辅助功能权限
    # check_macos_permissions() 要么返回 True，要么阻塞等待授权然后重启
    if sys.platform == "darwin":
        from daobidao.backends.hotkey_macos import check_macos_permissions

        check_macos_permissions()

    # 启动序列前置:检测并清理占着 settings_port 的旧实例。
    # 避免 SettingsServer.start() 因端口被占抛 OSError 静默崩溃,
    # 实现"双击启动 = 重启"的 UX。详见 docs/31-启动时清理已有实例/。
    if not args.allow_multiple:
        from daobidao.single_instance import kill_stale_instance

        settings_port = config.get("settings_port", 51230)
        if not kill_stale_instance(settings_port):
            logger.error(
                "stale_instance_blocked_startup",
                port=settings_port,
                message=t("main.stale_instance_blocked", port=settings_port),
            )
            sys.exit(1)

    # 创建主控制器（深拷贝解耦 wi.config 与 config_mgr._config 引用）
    wi = WhisperInput(copy.deepcopy(config))
    wi.set_engine_rollback_callback(
        lambda failed, prev: config_mgr.compare_and_set_and_save(
            "engine", failed, prev
        )
    )
    wi.start_worker()

    # 启动设置服务器
    from daobidao.settings_server import SettingsServer

    settings_server = SettingsServer(
        config_manager=config_mgr,
        on_config_changed=wi.on_config_changed,
        port=config.get("settings_port", 51230),
        stt_switch_status_getter=wi.stt_switch_status,
        download_manager=wi.download_manager,
        casing_dict_manager=wi.casing_dict_manager,
    )
    settings_server.start()

    # 初始化录音浮窗
    try:
        from daobidao.overlay import RecordingOverlay

        wi.set_overlay(RecordingOverlay())
    except ImportError:
        logger.warning("overlay_unavailable", message=t("main.overlay_unavail"))

    # 热键 listener 先构造、先挂信号处理器,**再** preload。
    #
    # 37 轮:preload 首启要同步下几百 MB 模型,可能几分钟。信号处理器原来挂在
    # preload 之后,那段窗口里 Ctrl+C 会以 KeyboardInterrupt(BaseException)
    # 直接冒出 main() —— 不打 shutting_down、不停 worker、不关 settings
    # server、不收 PortAudio;被 kill_stale_instance 的 SIGTERM 命中同理。
    # 构造 listener 不会开始监听(listen 在 start() 里),stop() 对没 start 过的
    # listener 也是安全的,所以可以放心提前。
    listener = HotkeyListener(
        hotkey=hotkey,
        on_press=wi.on_key_press,
        on_release=wi.on_key_release,
    )

    # 优雅退出：托盘菜单和信号共用一套清理逻辑
    #
    # 注意：Linux 下托盘菜单的 quit 回调跑在 pystray daemon 线程里，
    # 在那里调用 sys.exit() 只会干掉该线程、不会让主线程退出。
    # 用 Event 把"该退出了"信号从任意线程传回主线程，由主线程统一 sys.exit。
    _shutting_down = False
    _shutdown_event = threading.Event()
    # 提前声明:shutdown() 要能停掉托盘,否则 macOS 下 icon.run() 阻塞着主线程、
    # 而信号触发的 shutdown 拿不到它的引用,进程只能被 SIGKILL。
    tray_icon = None
    # terminate_portaudio 超时时置位,末尾走 os._exit(0) 跳过 atexit。
    # 见 docs/24-退出路径CoreAudio死锁修复/。
    _force_exit = False

    def shutdown():
        nonlocal _shutting_down, _force_exit
        if _shutting_down:
            return
        _shutting_down = True
        if tray_icon is not None:
            with contextlib.suppress(Exception):
                tray_icon.stop()
        logger.info("shutting_down", message=t("main.shutting_down"))
        with contextlib.suppress(Exception):
            listener.stop()
        with contextlib.suppress(Exception):
            wi.stop_worker()
        # worker 停完再关 PortAudio,保证此时没有 start/stop stream 在飞。
        if not terminate_portaudio(timeout=2.0):
            _force_exit = True
        with contextlib.suppress(Exception):
            settings_server.stop()
        _shutdown_event.set()

    def _final_exit() -> None:
        if _force_exit:
            logger.warning(
                "force_exit",
                message="PortAudio 未能及时终止,跳过 Python finalize 强退",
            )
            os._exit(0)
        sys.exit(0)

    def signal_handler(sig, frame):
        shutdown()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # 预加载模型(首启可能在这里下载数分钟 —— 上面的信号处理器已就位)
    if not args.no_preload:
        wi.preload_model()

    # preload 期间收到过信号 → 此处必须直接退。
    #
    # Python 的信号处理器 return 之后主线程**回到被打断处继续跑** —— 也就是
    # 说 shutdown() 已经把 listener / worker / PortAudio / settings server 全
    # 收了,下载却还会跑完剩下的几分钟,然后一路装配下去。少了这个检查,macOS
    # 上会走到 tray_icon.run() 永久阻塞(第二次 Ctrl+C 被 _shutting_down 挡掉),
    # 表现为"打印了正在退出、端口也放了,进程却还在",只能 SIGKILL。
    if _shutting_down:
        _final_exit()
        return

    listener.start()

    logger.info(
        "ready",
        message=t("main.ready"),
        exit_hint=t("main.exit_hint"),
    )

    # 启动系统托盘
    run_tray = None
    if not args.no_tray:
        try:
            from daobidao.tray import run_tray
        except ImportError:
            logger.warning("tray_unavailable", message=t("main.no_tray"))

    if run_tray is not None:
        tray_icon = run_tray(wi, settings_server, on_quit=shutdown)
        # 模型已预加载完，同步状态到托盘图标
        if not args.no_preload:
            wi._notify_status("ready")
        if tray_icon is not None:
            # macOS: icon.run() 阻塞主线程（AppKit 要求）
            tray_icon.run()
            _final_exit()
            return

    # Linux 或 --no-tray: 主线程等 shutdown 事件（信号或托盘 quit 回调触发）
    _shutdown_event.wait()
    _final_exit()


if __name__ == "__main__":
    main()
