"""Tests for Linux XDG desktop entry & icon installer.

All tests isolate XDG_DATA_HOME, HOME, PATH, sys.argv, sys.executable, and
subprocess calls so real ~/.local/share is never touched.
"""

from __future__ import annotations

import io
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from daobidao.backends import desktop_linux as dl


def _make_executable(path: Path, content: str = "#!/bin/sh\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _isolate_env(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    data_home = tmp_path / "data"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(sys, "argv", ["python", "-m", "daobidao"])
    monkeypatch.setattr(sys, "executable", str(tmp_path / "venv/bin/python"))
    return home, data_home


# --- XDG data home ---


def test_xdg_data_home_honors_abs_and_falls_back(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    abs_dir = tmp_path / "xdg-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(abs_dir))
    assert dl._xdg_data_home() == abs_dir
    assert dl.get_desktop_file_path() == (
        abs_dir / "applications" / "daobidao.desktop"
    )
    assert dl.get_icon_file_path() == (
        abs_dir / "icons" / "hicolor" / "256x256" / "apps" / "daobidao.png"
    )

    for bad_val in ("", "   ", "relative/share"):
        monkeypatch.setenv("XDG_DATA_HOME", bad_val)
        assert dl._xdg_data_home() == home / ".local" / "share"

    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert dl._xdg_data_home() == home / ".local" / "share"


# --- resolve_exec_command ---


def test_resolve_exec_preserves_symlink_argv0(monkeypatch, tmp_path):
    home, _ = _isolate_env(monkeypatch, tmp_path)
    real_bin = _make_executable(tmp_path / "tool-venv/bin/daobidao")
    symlink_bin = home / ".local/bin/daobidao"
    symlink_bin.parent.mkdir(parents=True)
    symlink_bin.symlink_to(real_bin)

    monkeypatch.setenv("PATH", str(symlink_bin.parent))
    monkeypatch.setattr(sys, "argv", [str(symlink_bin)])
    assert dl.resolve_exec_command() == str(symlink_bin)


def test_resolve_exec_prefers_which_symlink_when_samefile(
    monkeypatch, tmp_path
):
    home, _ = _isolate_env(monkeypatch, tmp_path)
    real_bin = _make_executable(tmp_path / "tool-venv/bin/daobidao")
    symlink_bin = home / ".local/bin/daobidao"
    symlink_bin.parent.mkdir(parents=True)
    symlink_bin.symlink_to(real_bin)

    monkeypatch.setenv("PATH", str(symlink_bin.parent))
    monkeypatch.setattr(sys, "argv", [str(real_bin)])
    assert dl.resolve_exec_command() == str(symlink_bin)


def test_resolve_exec_samefile_permission_error_logs_warning(
    monkeypatch, tmp_path
):
    home, _ = _isolate_env(monkeypatch, tmp_path)
    real_bin = _make_executable(tmp_path / "tool-venv/bin/daobidao")
    symlink_bin = _make_executable(home / ".local/bin/daobidao")
    monkeypatch.setenv("PATH", str(symlink_bin.parent))
    monkeypatch.setattr(sys, "argv", [str(real_bin)])

    with (
        patch(
            "daobidao.backends.desktop_linux.os.path.samefile",
            side_effect=PermissionError("denied"),
        ),
        patch("daobidao.backends.desktop_linux.logger.warning") as mock_warn,
    ):
        assert dl.resolve_exec_command() == str(real_bin)

    mock_warn.assert_called_once()
    assert mock_warn.call_args.args[0] == "desktop_exec_samefile_failed"


def test_resolve_exec_preserves_distinct_custom_venv_argv0(
    monkeypatch, tmp_path
):
    home, _ = _isolate_env(monkeypatch, tmp_path)
    other_bin = _make_executable(home / ".local/bin/daobidao")
    custom_bin = _make_executable(tmp_path / "custom-venv/bin/daobidao")

    monkeypatch.setenv("PATH", str(other_bin.parent))
    monkeypatch.setattr(sys, "argv", [str(custom_bin)])
    assert dl.resolve_exec_command() == str(custom_bin)


def test_resolve_exec_module_invocation_fallback_order(monkeypatch, tmp_path):
    home, _ = _isolate_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "pkg/__main__.py")])

    # 4. Neither which, sibling, nor ~/.local/bin exists -> bare command
    assert dl.resolve_exec_command() == "daobidao"

    # 3. ~/.local/bin/daobidao
    local_bin = _make_executable(home / ".local/bin/daobidao")
    assert dl.resolve_exec_command() == str(local_bin)

    # 2. Path(sys.executable).parent / "daobidao"
    sibling_bin = _make_executable(Path(sys.executable).parent / "daobidao")
    assert dl.resolve_exec_command() == str(sibling_bin)

    # 1. shutil.which("daobidao")
    path_bin = _make_executable(tmp_path / "bin-on-path/daobidao")
    monkeypatch.setenv("PATH", str(path_bin.parent))
    assert dl.resolve_exec_command() == str(path_bin)


def test_resolve_exec_ignores_bare_argv0_in_cwd(monkeypatch, tmp_path):
    _isolate_env(monkeypatch, tmp_path)
    _make_executable(tmp_path / "daobidao")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["daobidao"])
    assert dl.resolve_exec_command() == "daobidao"


# --- quoting & rendering ---


def test_quote_desktop_exec_arg_and_render():
    assert dl._quote_desktop_exec_arg("/home/user/.local/bin/daobidao") == (
        "/home/user/.local/bin/daobidao"
    )
    assert dl._quote_desktop_exec_arg("/home/my user/.local/bin/daobidao") == (
        '"/home/my user/.local/bin/daobidao"'
    )
    assert dl._quote_desktop_exec_arg('/tmp/a b/100%/c\\d"e$f`g') == (
        '"/tmp/a b/100%%/c\\\\\\\\d\\\\"e\\\\$f\\\\`g"'
    )
    assert dl._quote_desktop_exec_arg("/tmp/100%/daobidao") == (
        "/tmp/100%%/daobidao"
    )
    assert dl._quote_desktop_exec_arg("/tmp/a\rb/daobidao") == (
        '"/tmp/a\\rb/daobidao"'
    )

    rendered = dl.render_desktop_entry("/home/my user/.local/bin/daobidao")
    assert rendered.endswith("\n")
    assert 'Exec="/home/my user/.local/bin/daobidao"' in rendered
    assert "Name[zh_CN]=叨逼叨" in rendered
    assert "Icon=daobidao" in rendered
    assert "Categories=Utility;Accessibility;" in rendered
    assert "Type=Application" in rendered


# --- install / ensure / uninstall ---


def test_install_desktop_entry_writes_files_and_refreshes_caches(
    monkeypatch, tmp_path
):
    _, data_home = _isolate_env(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        if name in ("update-desktop-database", "gtk-update-icon-cache"):
            return f"/usr/bin/{name}"
        return None

    def fake_run(cmd, **kwargs):
        assert kwargs.get("check") is False
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    with (
        patch("daobidao.backends.desktop_linux.shutil.which", fake_which),
        patch("daobidao.backends.desktop_linux.subprocess.run", fake_run),
    ):
        desktop_path = dl.install_desktop_entry("/opt/bin/daobidao")

    expected_desktop = data_home / "applications" / "daobidao.desktop"
    expected_icon = (
        data_home / "icons" / "hicolor" / "256x256" / "apps" / "daobidao.png"
    )
    assert desktop_path == expected_desktop
    assert expected_desktop.is_file()
    assert stat.S_IMODE(expected_desktop.stat().st_mode) == 0o644
    assert "Exec=/opt/bin/daobidao" in expected_desktop.read_text(
        encoding="utf-8"
    )
    assert expected_icon.is_file()
    assert stat.S_IMODE(expected_icon.stat().st_mode) == 0o644
    with Image.open(io.BytesIO(expected_icon.read_bytes())) as im:
        assert im.size == (256, 256)
        assert im.format == "PNG"

    assert calls == [
        ["/usr/bin/update-desktop-database", str(data_home / "applications")],
        [
            "/usr/bin/gtk-update-icon-cache",
            "-q",
            "-t",
            "-f",
            str(data_home / "icons" / "hicolor"),
        ],
    ]


def test_install_tolerates_missing_tools_errors_and_pillow_fallback(
    monkeypatch, tmp_path
):
    _, data_home = _isolate_env(monkeypatch, tmp_path)

    # Missing helper tools
    with (
        patch(
            "daobidao.backends.desktop_linux.shutil.which", return_value=None
        ),
        patch("daobidao.backends.desktop_linux.subprocess.run") as mock_run,
    ):
        dl.install_desktop_entry("/opt/bin/daobidao")
    mock_run.assert_not_called()

    # Cache tool errors & nonzero exit ignored + Pillow resize failure fallback
    with (
        patch(
            "daobidao.backends.desktop_linux.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}",
        ),
        patch(
            "daobidao.backends.desktop_linux.subprocess.run",
            side_effect=[
                OSError("boom"),
                subprocess.CompletedProcess([], 1, b"", b"err"),
            ],
        ),
        patch("PIL.Image.open", side_effect=RuntimeError("no pillow")),
    ):
        dl.install_desktop_entry("/opt/bin/daobidao")

    icon_path = (
        data_home / "icons" / "hicolor" / "256x256" / "apps" / "daobidao.png"
    )
    assert icon_path.is_file()
    assert icon_path.stat().st_size > 0


def test_ensure_desktop_entry_idempotent_and_heals_stale_or_missing_icon(
    monkeypatch, tmp_path
):
    _isolate_env(monkeypatch, tmp_path)
    refresh_calls: list[tuple[Path, Path]] = []

    monkeypatch.setattr(
        dl,
        "_refresh_desktop_caches",
        lambda apps, hicolor: refresh_calls.append((apps, hicolor)),
    )

    first = dl.ensure_desktop_entry("/opt/bin/daobidao")
    assert first == dl.get_desktop_file_path()
    assert len(refresh_calls) == 1

    # Second call is a no-op
    assert dl.ensure_desktop_entry("/opt/bin/daobidao") is None
    assert len(refresh_calls) == 1

    # Stale Exec= triggers reinstall
    first.write_text("[Desktop Entry]\nExec=daobidao\n", encoding="utf-8")
    assert dl.ensure_desktop_entry("/opt/bin/daobidao") == first
    assert "Exec=/opt/bin/daobidao" in first.read_text(encoding="utf-8")
    assert len(refresh_calls) == 2

    # Empty/missing icon triggers reinstall
    icon = dl.get_icon_file_path()
    icon.write_bytes(b"")
    assert dl.ensure_desktop_entry("/opt/bin/daobidao") == first
    assert icon.stat().st_size > 0
    assert len(refresh_calls) == 3

    icon.unlink()
    assert dl.ensure_desktop_entry("/opt/bin/daobidao") == first
    assert icon.is_file()
    assert len(refresh_calls) == 4

    # Corrupt non-UTF-8 .desktop heals instead of raising UnicodeDecodeError
    first.write_bytes(b"\xff\xfe\x00")
    assert dl.ensure_desktop_entry("/opt/bin/daobidao") == first
    assert "Exec=/opt/bin/daobidao" in first.read_text(encoding="utf-8")
    assert len(refresh_calls) == 5


def test_uninstall_desktop_entry_removes_and_is_idempotent(
    monkeypatch, tmp_path
):
    _isolate_env(monkeypatch, tmp_path)
    refresh_calls: list[tuple[Path, Path]] = []
    monkeypatch.setattr(
        dl,
        "_refresh_desktop_caches",
        lambda apps, hicolor: refresh_calls.append((apps, hicolor)),
    )

    desktop = dl.install_desktop_entry("/opt/bin/daobidao")
    icon = dl.get_icon_file_path()
    assert desktop.is_file() and icon.is_file()
    assert len(refresh_calls) == 1

    removed = dl.uninstall_desktop_entry()
    assert removed == [desktop, icon]
    assert not desktop.exists()
    assert not icon.exists()
    assert len(refresh_calls) == 2

    # Second uninstall is a no-op
    assert dl.uninstall_desktop_entry() == []
    assert len(refresh_calls) == 2

    # Broken symlinks are removed
    desktop.parent.mkdir(parents=True, exist_ok=True)
    desktop.symlink_to(tmp_path / "missing-target")
    assert desktop.is_symlink()
    assert dl.uninstall_desktop_entry() == [desktop]
    assert not desktop.is_symlink()
    assert len(refresh_calls) == 3


def test_uninstall_keeps_icon_when_desktop_unlink_fails(monkeypatch, tmp_path):
    _isolate_env(monkeypatch, tmp_path)
    refresh_calls: list[tuple[Path, Path]] = []
    monkeypatch.setattr(
        dl,
        "_refresh_desktop_caches",
        lambda apps, hicolor: refresh_calls.append((apps, hicolor)),
    )

    desktop = dl.install_desktop_entry("/opt/bin/daobidao")
    icon = dl.get_icon_file_path()
    orig_unlink = Path.unlink

    def fake_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == desktop:
            raise PermissionError("read-only applications dir")
        orig_unlink(self, missing_ok=missing_ok)

    with patch.object(Path, "unlink", fake_unlink):
        removed = dl.uninstall_desktop_entry()

    assert removed == []
    assert desktop.is_file()
    assert icon.is_file()
    assert len(refresh_calls) == 1
