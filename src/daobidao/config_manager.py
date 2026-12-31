"""配置管理器 - 统一管理配置文件的读取、写入和路径解析。"""

import contextlib
import copy
import os
import shutil
import tempfile
import threading
from importlib.resources import as_file, files
from pathlib import Path

import yaml

from daobidao.backends import IS_MACOS

# 用户配置目录（按平台,installed / bundled 模式使用）
if IS_MACOS:
    CONFIG_DIR = os.path.join(
        os.path.expanduser("~/Library/Application Support"),
        "Daobidao",
    )
else:
    CONFIG_DIR = os.path.join(
        os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
        "daobidao",
    )

# 默认配置（按平台）
DEFAULT_CONFIG = {
    "engine": "qwen3",
    "hotkey_linux": "KEY_RIGHTCTRL",
    "hotkey_macos": "KEY_RIGHTMETA",  # 右 Command，MacBook 无右 Ctrl
    "audio": {
        "sample_rate": 16000,
        "channels": 1,
    },
    "qwen3": {
        "variant": "0.6B",  # "0.6B" (快) 或 "1.7B" (更准)
        "streaming_mode": True,  # 28 轮:按住说话时边说边出字
        "language_mode": "mixed",  # "mixed" | "auto" | "zh" | "en"
        "device": "auto",  # "auto" | "cpu" | "cuda" | "coreml"
        "hotwords": [],  # 自定义热词列表
    },
    "cloud": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key": "",
        "model": "qwen3-asr-flash",
        "timeout_s": 15.0,
        "api_style": "auto",  # "auto" | "chat_completions" | "dashscope_native" | "audio_transcriptions"
    },
    "postprocess": {
        "itn_enabled": True,  # 中文数字转阿拉伯数字 (一二三 -> 123)
        "cjk_latin_spacing": True,  # 中英文/数字间自动加空格
        "english_casing": True,  # 常见技术词/品牌大小写规范化
        "online_casing_dict": True,  # 后台定期同步开源技术词表
        "remove_fillers": False,  # 口语语气词/口吃清理(可选)
        "replacements": {},  # 自定义替换词典: {错词: 正确词}
    },
    "llm_polish": {
        "enabled": False,  # 可选 AI 智能润色(非流式模式生效)
        "base_url": "http://127.0.0.1:11434/v1",
        "api_key": "",
        "model": "qwen3.5:4b",
        "timeout_s": 4.0,
        "disable_thinking": True,  # 自动抑制思考模型推理链输出
    },
    "sound": {
        "enabled": True,
        "start_linux": "/usr/share/sounds/freedesktop/stereo/message.oga",
        "stop_linux": "/usr/share/sounds/freedesktop/stereo/complete.oga",
        "start_macos": "/System/Library/Sounds/Tink.aiff",
        "stop_macos": "/System/Library/Sounds/Pop.aiff",
    },
    "settings_port": 51230,
    "overlay": {
        "enabled": True,
    },
    "tray_status": {
        "enabled": True,
    },
    "ui": {
        "language": "zh",
    },
    "update": {
        "check_enabled": True,
    },
    "log_level": "INFO",
}

# 当前平台使用的 sound 配置键后缀
_SOUND_SUFFIX = "_macos" if IS_MACOS else "_linux"

# 当前平台使用的 hotkey 配置键名
HOTKEY_CONFIG_KEY = "hotkey_macos" if IS_MACOS else "hotkey_linux"


def _deep_merge(base: dict, override: dict) -> dict:
    """深度合并两个字典，override 覆盖 base。

    Deep-copies `base` so嵌套 dict 即使没被 override 覆盖,也是独立副本;
    后续 ConfigManager.set() 等就地修改不会污染 DEFAULT_CONFIG。
    """
    result = copy.deepcopy(base)
    for key, value in override.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _find_project_root() -> Path | None:
    """Dev 模式探测:从 daobidao 包目录向上找,返回同时包含
    .git/ 和 pyproject.toml 的仓库根目录。找不到则为已安装/打包模式。
    """
    pkg_file = files("daobidao") / "__init__.py"
    try:
        pkg_dir = Path(str(pkg_file)).parent
    except (TypeError, OSError):
        return None
    for candidate in [pkg_dir, *pkg_dir.parents]:
        if (candidate / ".git").is_dir() and (
            candidate / "pyproject.toml"
        ).is_file():
            return candidate
    return None


def _migrate_legacy(cfg: dict) -> tuple[dict, bool]:
    """把 ≤ 0.7.3 的 SenseVoice 配置升级到 Qwen3-ASR。

    老配置字段(engine: sensevoice, sensevoice: {...})整个被替换为
    engine: qwen3 + qwen3.variant: 0.6B。返回 (new_cfg, changed_bool),
    changed 为 True 时调用方会把结果写回磁盘。
    """
    if not isinstance(cfg, dict):
        return cfg, False

    out = dict(cfg)
    changed = False

    engine = out.get("engine")
    if engine == "sensevoice":
        out["engine"] = "qwen3"
        changed = True

    if "sensevoice" in out:
        out.pop("sensevoice", None)
        changed = True

    if changed and "qwen3" not in out:
        out["qwen3"] = {"variant": "0.6B"}

    return out, changed


def _copy_example_config(dest: str) -> None:
    """把 package 里的 config.example.yaml 拷贝到指定路径。"""
    example = files("daobidao.assets") / "config.example.yaml"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with as_file(example) as src:
        shutil.copy2(src, dest)


class ConfigManager:
    """配置管理器，支持开发模式和安装模式。

    路径解析优先级：
    1. 命令行指定的路径
    2. 仓库根目录下的 config.yaml（开发模式,通过 .git + pyproject.toml 探测）
    3. ~/.config/daobidao/config.yaml（安装/打包模式）
    """

    def __init__(self, config_path: str | None = None):
        self._lock = threading.RLock()
        self._path = self._resolve_path(config_path)
        self._config: dict = {}
        self._file_config: dict = {}
        self.load()

    @staticmethod
    def _resolve_path(config_path: str | None) -> str:
        """解析配置文件路径。"""
        # 命令行显式指定
        if config_path:
            return os.path.abspath(config_path)

        # 开发模式:仓库根目录的 config.yaml
        project_root = _find_project_root()
        if project_root is not None:
            project_config = str(project_root / "config.yaml")
            if not os.path.exists(project_config):
                _copy_example_config(project_config)
            return project_config

        # 安装/打包模式:平台用户配置目录
        user_config = os.path.join(CONFIG_DIR, "config.yaml")
        if not os.path.exists(user_config):
            _copy_example_config(user_config)
        return user_config

    @property
    def path(self) -> str:
        return self._path

    @property
    def config(self) -> dict:
        return self._config

    @property
    def file_config(self) -> dict:
        """用户配置文件里的原始内容(未与 DEFAULT_CONFIG 合并)。

        为什么需要它:``config`` 是深合并后的视图,``DEFAULT_CONFIG`` 里的键
        **永远存在**,所以「用户到底有没有显式设置这一项」在那份视图里问不出来
        —— 例如 ``log_level`` 默认值就是 "INFO",于是"没设"和"显式设成 INFO"
        长得一模一样。要区分二者只能看文件本身。
        """
        with self._lock:
            return copy.deepcopy(self._file_config)

    def load(self) -> dict:
        """加载配置文件，合并默认值。"""
        with self._lock:
            if os.path.exists(self._path):
                with open(self._path, encoding="utf-8") as f:
                    file_config = yaml.safe_load(f) or {}
            else:
                file_config = {}

            self._file_config = file_config

            migrated, changed = _migrate_legacy(file_config)
            self._config = _deep_merge(DEFAULT_CONFIG, migrated)

            # 自动持久化迁移结果,这样老用户无感知升级到 Qwen3-ASR
            if changed and os.path.exists(self._path):
                self.save()

            return self._config

    def load_copy(self) -> dict:
        """线程安全地重新加载磁盘配置并返回独立深拷贝。"""
        with self._lock:
            return copy.deepcopy(self.load())

    def save(self, config: dict | None = None) -> None:
        """原子保存配置到文件（同目录临时文件 + ``os.replace``）。"""
        with self._lock:
            if config is not None:
                self._config = config

            parent_dir = os.path.dirname(self._path) or "."
            os.makedirs(parent_dir, exist_ok=True)

            # 生成带注释的 YAML 并通过同目录临时文件原子替换
            content = self._generate_yaml(self._config)
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=parent_dir,
                    prefix=".config.",
                    suffix=".tmp",
                    delete=False,
                ) as f:
                    tmp_path = f.name
                    f.write(content)
                    f.flush()
                os.replace(tmp_path, self._path)
                tmp_path = None
            finally:
                if tmp_path is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_path)

    def get(self, key: str, default=None):
        """获取配置值，支持点号分隔的路径如 'qwen3.variant'。"""
        with self._lock:
            keys = key.split(".")
            value = self._config
            for k in keys:
                if isinstance(value, dict) and k in value:
                    value = value[k]
                else:
                    return default
            return value

    def set(self, key: str, value) -> None:
        """设置配置值，支持点号分隔的路径。"""
        with self._lock:
            keys = key.split(".")
            target = self._config
            for k in keys[:-1]:
                if k not in target or not isinstance(target[k], dict):
                    target[k] = {}
                target = target[k]
            target[keys[-1]] = value

    def update_and_save(self, items: dict) -> None:
        """在同一把锁内批量写入键值并原子保存。"""
        with self._lock:
            for key, value in items.items():
                self.set(key, value)
            self.save()

    def compare_and_set_and_save(self, key: str, expected, value) -> bool:
        """仅当当前值等于 ``expected`` 时更新并原子保存。"""
        with self._lock:
            if self.get(key) != expected:
                return False
            self.set(key, value)
            self.save()
            return True

    @staticmethod
    def _generate_yaml(config: dict) -> str:
        """生成带注释的 YAML 配置。"""
        lines = ["# 叨逼叨 (daobidao) - 语音输入配置", ""]

        lines.append("# STT 引擎: qwen3 (本地模型) 或 cloud (云端 API)")
        lines.append(f"engine: {config.get('engine', 'qwen3')}")
        lines.append("")

        lines.append("# 快捷键配置（按平台分别设置）")
        lines.append(
            "# Linux 可选: KEY_RIGHTCTRL, KEY_LEFTCTRL,"
            " KEY_RIGHTALT, KEY_LEFTALT,"
        )
        lines.append(
            "#             KEY_RIGHTMETA, KEY_LEFTMETA,"
            " KEY_CAPSLOCK, KEY_F1-F12"
        )
        lines.append(
            f"hotkey_linux: {config.get('hotkey_linux', 'KEY_RIGHTCTRL')}"
        )
        lines.append(
            "# macOS 可选: KEY_RIGHTMETA, KEY_LEFTMETA (Command),"
            " KEY_RIGHTCTRL, KEY_LEFTCTRL,"
        )
        lines.append(
            "#             KEY_RIGHTALT, KEY_LEFTALT (Option),"
            " KEY_CAPSLOCK, KEY_F1/F2/F5/F12"
        )
        lines.append(
            f"hotkey_macos: {config.get('hotkey_macos', 'KEY_RIGHTMETA')}"
        )
        lines.append("")

        lines.append("# 音频配置")
        lines.append("audio:")
        audio = config.get("audio", {})
        lines.append(f"  sample_rate: {audio.get('sample_rate', 16000)}")
        lines.append(f"  channels: {audio.get('channels', 1)}")
        lines.append("")

        lines.append("# Qwen3-ASR 本地模型配置")
        lines.append(
            "# 首次启动通过 modelscope.snapshot_download 从 ModelScope 下载,"
        )
        lines.append(
            "# 缓存在 ~/.cache/modelscope/hub/,国内 CDN 直连,之后永久离线。"
        )
        lines.append("# variant: 0.6B (~990MB 下载 / ~1.5GB 内存,默认) 或")
        lines.append("#          1.7B (~2.4GB 下载 / ~3GB 内存,识别更准)")
        lines.append("qwen3:")
        qw = config.get("qwen3", {})
        variant = qw.get("variant", "0.6B")
        lines.append(f'  variant: "{variant}"')
        streaming = "true" if qw.get("streaming_mode", True) else "false"
        lines.append("  # 流式识别:按住热键说话时边说边出字(28 轮)")
        lines.append(f"  streaming_mode: {streaming}")
        lang_mode = qw.get("language_mode", "mixed")
        lines.append("  # 语种策略: mixed (中英混合推荐) / auto / zh / en")
        lines.append(f'  language_mode: "{lang_mode}"')
        device = qw.get("device", "auto")
        lines.append("  # 推理设备: auto / cpu / cuda / coreml")
        lines.append(f'  device: "{device}"')
        hotwords = qw.get("hotwords") or []
        lines.append("  # 自定义热词(用于引导专有名词识别)")
        if hotwords:
            hw_yaml = yaml.safe_dump(
                {"hotwords": list(hotwords)},
                allow_unicode=True,
                default_flow_style=False,
                sort_keys=False,
            ).strip()
            lines.extend(f"  {hw_line}" for hw_line in hw_yaml.splitlines())
        else:
            lines.append("  hotwords: []")
        lines.append("")

        lines.append("# 云端语音识别 API 配置 (engine: cloud 时生效)")
        lines.append("cloud:")
        cloud = config.get("cloud") or {}
        raw_cloud_timeout = cloud.get("timeout_s", 15.0)
        try:
            cloud_timeout = float(raw_cloud_timeout)
        except (TypeError, ValueError):
            cloud_timeout = 15.0
        if not (
            cloud_timeout == cloud_timeout
            and abs(cloud_timeout) != float("inf")
        ):
            cloud_timeout = 15.0
        raw_cloud_base_url = cloud.get("base_url")
        raw_cloud_api_key = cloud.get("api_key")
        raw_cloud_model = cloud.get("model")
        raw_cloud_api_style = cloud.get("api_style")
        cloud_dumped = yaml.safe_dump(
            {
                "base_url": (
                    "https://dashscope.aliyuncs.com/compatible-mode/v1"
                    if raw_cloud_base_url is None
                    else str(raw_cloud_base_url)
                ),
                "api_key": (
                    "" if raw_cloud_api_key is None else str(raw_cloud_api_key)
                ),
                "model": (
                    "qwen3-asr-flash"
                    if raw_cloud_model is None
                    else str(raw_cloud_model)
                ),
                "timeout_s": cloud_timeout,
                "api_style": (
                    "auto"
                    if raw_cloud_api_style is None
                    else str(raw_cloud_api_style)
                ),
            },
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
        ).strip()
        lines.extend(f"  {c_line}" for c_line in cloud_dumped.splitlines())
        lines.append("")

        lines.append(
            "# 文本后处理(ITN 数字转换 / 中英空格 / 大小写 / 替换词典)"
        )
        lines.append("postprocess:")
        pp = config.get("postprocess", {})
        for key, default in (
            ("itn_enabled", True),
            ("cjk_latin_spacing", True),
            ("english_casing", True),
            ("online_casing_dict", True),
            ("remove_fillers", False),
        ):
            val = "true" if pp.get(key, default) else "false"
            lines.append(f"  {key}: {val}")
        repl = pp.get("replacements") or {}
        if repl:
            repl_yaml = yaml.safe_dump(
                {"replacements": dict(repl)},
                allow_unicode=True,
                default_flow_style=False,
                sort_keys=False,
            ).strip()
            lines.extend(f"  {r_line}" for r_line in repl_yaml.splitlines())
        else:
            lines.append("  replacements: {}")
        lines.append("")

        lines.append("# 可选 AI 智能润色(支持本地 Ollama / OpenAI 兼容 API)")
        lines.append("llm_polish:")
        llm = config.get("llm_polish", {})
        llm_enabled = "true" if llm.get("enabled", False) else "false"
        lines.append(f"  enabled: {llm_enabled}")
        raw_timeout = llm.get("timeout_s", 4.0)
        try:
            llm_timeout = float(raw_timeout)
        except (TypeError, ValueError):
            llm_timeout = 4.0
        if not (
            llm_timeout == llm_timeout and abs(llm_timeout) != float("inf")
        ):
            llm_timeout = 4.0
        raw_base_url = llm.get("base_url")
        raw_api_key = llm.get("api_key")
        raw_model = llm.get("model")
        llm_dumped = yaml.safe_dump(
            {
                "base_url": (
                    "http://127.0.0.1:11434/v1"
                    if raw_base_url is None
                    else str(raw_base_url)
                ),
                "api_key": "" if raw_api_key is None else str(raw_api_key),
                "model": "qwen3.5:4b" if raw_model is None else str(raw_model),
                "timeout_s": llm_timeout,
                "disable_thinking": bool(llm.get("disable_thinking", True)),
            },
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
        ).strip()
        lines.extend(f"  {l_line}" for l_line in llm_dumped.splitlines())
        lines.append("")

        lines.append("# 提示音（按平台分别设置路径）")
        lines.append("sound:")
        sound = config.get("sound", {})
        enabled = "true" if sound.get("enabled", True) else "false"
        lines.append(f"  enabled: {enabled}")
        lines.append(f"  start_linux: {sound.get('start_linux', '')}")
        lines.append(f"  stop_linux: {sound.get('stop_linux', '')}")
        lines.append(f"  start_macos: {sound.get('start_macos', '')}")
        lines.append(f"  stop_macos: {sound.get('stop_macos', '')}")
        lines.append("")

        lines.append("# 设置页面端口")
        lines.append(f"settings_port: {config.get('settings_port', 51230)}")
        lines.append("")

        lines.append("# 录音浮窗")
        lines.append("overlay:")
        overlay = config.get("overlay", {})
        ov_enabled = "true" if overlay.get("enabled", True) else "false"
        lines.append(f"  enabled: {ov_enabled}")
        lines.append("")

        lines.append("# 托盘图标状态")
        lines.append("tray_status:")
        tray_st = config.get("tray_status", {})
        ts_enabled = "true" if tray_st.get("enabled", True) else "false"
        lines.append(f"  enabled: {ts_enabled}")
        lines.append("")

        lines.append("# 界面语言 (zh / en / fr)")
        lines.append("ui:")
        ui = config.get("ui", {})
        lines.append(f"  language: {ui.get('language', 'zh')}")
        lines.append("")

        return "\n".join(lines)
