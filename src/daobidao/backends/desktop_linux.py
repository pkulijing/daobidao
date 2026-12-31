"""Linux XDG desktop entry & application icon installation."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
from importlib.resources import files
from pathlib import Path

from daobidao.logger import get_logger

logger = get_logger(__name__)

DESKTOP_FILENAME = "daobidao.desktop"
ICON_FILENAME = "daobidao.png"
ICON_SIZE = 256
_EXEC_RESERVED_CHARS = frozenset(" \t\r\n\"'\\><~|&;$*?#()`")


def _xdg_data_home() -> Path:
    """Return absolute ``XDG_DATA_HOME``, falling back to ``~/.local/share``."""
    raw = os.environ.get("XDG_DATA_HOME", "").strip()
    if raw and os.path.isabs(raw):
        return Path(raw)
    return Path.home() / ".local" / "share"


def get_desktop_file_path() -> Path:
    """Return ``$XDG_DATA_HOME/applications/daobidao.desktop``."""
    return _xdg_data_home() / "applications" / DESKTOP_FILENAME


def get_icon_file_path() -> Path:
    """Return ``$XDG_DATA_HOME/icons/hicolor/256x256/apps/daobidao.png``."""
    return (
        _xdg_data_home()
        / "icons"
        / "hicolor"
        / f"{ICON_SIZE}x{ICON_SIZE}"
        / "apps"
        / ICON_FILENAME
    )


def _load_desktop_template() -> str:
    """Read the packaged ``daobidao.desktop`` template."""
    template = files("daobidao.assets") / DESKTOP_FILENAME
    return template.read_text(encoding="utf-8")


def _is_executable_file(path: str | Path) -> bool:
    p = str(path)
    return os.path.isfile(p) and os.access(p, os.X_OK)


def _quote_desktop_exec_arg(arg: str) -> str:
    """Quote a single argument for a Freedesktop ``Exec=`` entry."""
    escaped = arg.replace("%", "%%")
    if not escaped or any(ch in _EXEC_RESERVED_CHARS for ch in escaped):
        # 1) Exec double-quoted token escaping: \, ", $, `
        # 2) Key-file string escaping (runs before Exec parsing): \ -> \\, etc.
        escaped = (
            escaped.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
        escaped = (
            escaped.replace("\\", "\\\\")
            .replace("\t", "\\t")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        return f'"{escaped}"'
    return escaped


def resolve_exec_command() -> str:
    """Resolve the best executable path to put in ``Exec=``.

    Prefers a stable symlink on ``PATH`` (e.g. ``~/.local/bin/daobidao``) over
    the internal ``uv`` tool venv binary when both refer to the same file, so
    upgrades do not leave stale paths.
    """
    which_raw = shutil.which("daobidao")
    which_path = (
        os.path.abspath(which_raw)
        if which_raw and _is_executable_file(which_raw)
        else None
    )

    if sys.argv:
        argv0 = sys.argv[0]
        if (
            argv0
            and os.path.sep in argv0
            and os.path.basename(argv0) == "daobidao"
        ):
            candidate = os.path.abspath(argv0)
            if _is_executable_file(candidate):
                if which_path:
                    try:
                        if os.path.samefile(candidate, which_path):
                            return which_path
                    except OSError as exc:
                        logger.warning(
                            "desktop_exec_samefile_failed",
                            candidate=candidate,
                            which_path=which_path,
                            error=str(exc),
                        )
                return candidate

    if which_path:
        return which_path

    sibling = Path(sys.executable).parent / "daobidao"
    if _is_executable_file(sibling):
        return str(sibling)

    local_bin = Path.home() / ".local" / "bin" / "daobidao"
    if _is_executable_file(local_bin):
        return str(local_bin)

    return "daobidao"


def render_desktop_entry(exec_cmd: str | None = None) -> str:
    """Render ``daobidao.desktop`` with a resolved ``Exec=`` command."""
    cmd = resolve_exec_command() if exec_cmd is None else exec_cmd
    exec_line = f"Exec={_quote_desktop_exec_arg(cmd)}"
    template = _load_desktop_template()
    lines = template.splitlines()
    replaced = False
    for idx, line in enumerate(lines):
        if line.startswith("Exec="):
            lines[idx] = exec_line
            replaced = True
            break
    if not replaced:
        lines.append(exec_line)
    return "\n".join(lines) + "\n"


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            f.write(data)
            f.flush()
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _atomic_write_text(path: Path, content: str, mode: int = 0o644) -> None:
    _atomic_write_bytes(path, content.encode("utf-8"), mode=mode)


def _render_icon_bytes() -> bytes:
    """Return a 256×256 PNG icon, falling back to raw asset bytes on error."""
    raw = (files("daobidao.assets") / ICON_FILENAME).read_bytes()
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            resized = im.resize(
                (ICON_SIZE, ICON_SIZE),
                Image.Resampling.LANCZOS,
            )
            buf = io.BytesIO()
            resized.save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        return raw


def _refresh_desktop_caches(apps_dir: Path, hicolor_dir: Path) -> None:
    """Best-effort refresh of Linux desktop entry and icon caches."""
    update_db = shutil.which("update-desktop-database")
    if update_db:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [update_db, str(apps_dir)],
                capture_output=True,
                timeout=5,
                check=False,
            )

    update_icons = shutil.which("gtk-update-icon-cache")
    if update_icons:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [update_icons, "-q", "-t", "-f", str(hicolor_dir)],
                capture_output=True,
                timeout=5,
                check=False,
            )


def is_desktop_entry_current(exec_cmd: str | None = None) -> bool:
    """Return True when ``.desktop`` matches and icon exists and is non-empty."""
    desktop_path = get_desktop_file_path()
    icon_path = get_icon_file_path()
    try:
        if not desktop_path.is_file() or not icon_path.is_file():
            return False
        if icon_path.stat().st_size <= 0:
            return False
        return desktop_path.read_bytes() == render_desktop_entry(
            exec_cmd
        ).encode("utf-8")
    except OSError:
        return False


def install_desktop_entry(
    exec_cmd: str | None = None, *, refresh_cache: bool = True
) -> Path:
    """Install/update ``daobidao.desktop`` and icon under ``XDG_DATA_HOME``."""
    from daobidao.i18n import t

    desktop_path = get_desktop_file_path()
    icon_path = get_icon_file_path()
    _atomic_write_bytes(icon_path, _render_icon_bytes(), mode=0o644)
    _atomic_write_text(desktop_path, render_desktop_entry(exec_cmd), mode=0o644)
    if refresh_cache:
        _refresh_desktop_caches(
            desktop_path.parent,
            _xdg_data_home() / "icons" / "hicolor",
        )
    logger.info(
        "desktop_entry_installed",
        desktop_path=str(desktop_path),
        icon_path=str(icon_path),
        message=t("install.done", path=str(desktop_path)),
    )
    return desktop_path


def ensure_desktop_entry(exec_cmd: str | None = None) -> Path | None:
    """Install the desktop entry only if missing, empty, or out of date."""
    cmd = resolve_exec_command() if exec_cmd is None else exec_cmd
    if is_desktop_entry_current(cmd):
        return None
    return install_desktop_entry(cmd)


def uninstall_desktop_entry(*, refresh_cache: bool = True) -> list[Path]:
    """Remove installed ``daobidao.desktop`` and icon, returning removed paths."""
    removed: list[Path] = []
    desktop_path = get_desktop_file_path()
    icon_path = get_icon_file_path()
    if desktop_path.exists() or desktop_path.is_symlink():
        try:
            desktop_path.unlink()
            removed.append(desktop_path)
        except FileNotFoundError:
            pass
        except OSError:
            return removed
    if icon_path.exists() or icon_path.is_symlink():
        with contextlib.suppress(OSError):
            icon_path.unlink()
            removed.append(icon_path)
    if removed and refresh_cache:
        _refresh_desktop_caches(
            desktop_path.parent,
            _xdg_data_home() / "icons" / "hicolor",
        )
    return removed
