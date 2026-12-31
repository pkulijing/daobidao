"""Linux 自启动管理 - 使用 XDG autostart (.desktop 文件)。"""

import os
from pathlib import Path

from daobidao.backends import desktop_linux

# 自启动文件路径
AUTOSTART_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "autostart",
)
AUTOSTART_FILE = os.path.join(AUTOSTART_DIR, "daobidao.desktop")


def _load_desktop_template() -> str:
    """从 package data 读 .desktop 模板。"""
    return desktop_linux._load_desktop_template()


def is_autostart_enabled() -> bool:
    """检查是否已启用开机自启动。"""
    return os.path.exists(AUTOSTART_FILE)


def set_autostart(enabled: bool) -> None:
    """设置开机自启动。"""
    if enabled:
        content = desktop_linux.render_desktop_entry()
        desktop_linux._atomic_write_text(
            Path(AUTOSTART_FILE), content, mode=0o644
        )
    elif os.path.exists(AUTOSTART_FILE):
        os.remove(AUTOSTART_FILE)
