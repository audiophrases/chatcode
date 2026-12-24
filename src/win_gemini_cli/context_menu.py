"""Windows Explorer right-click context menu registration for chatcode."""

from __future__ import annotations

import shutil
import struct
import sys
from pathlib import Path

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows
    winreg = None  # type: ignore[assignment]

MENU_KEY_NAME = "chatcode"
MENU_LABEL = "Open with chatcode"
ICON_FILENAME = "chatcode.ico"
_LAYERS_PATH = r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"


def set_admin_launch(exe_path: Path, enabled: bool) -> None:
    """Change only ChatCode's RUNASADMIN compatibility flag."""
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _LAYERS_PATH, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        name = str(exe_path)
        try:
            current, _ = winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            current = ""
        flags = current.split()
        if enabled:
            if not any(flag.upper() == "RUNASADMIN" for flag in flags):
                flags = (flags or ["~"]) + ["RUNASADMIN"]
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, " ".join(flags))
        elif any(flag.upper() == "RUNASADMIN" for flag in flags):
            flags = [flag for flag in flags if flag.upper() != "RUNASADMIN"]
            if any(flag != "~" for flag in flags):
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, " ".join(flags))
            else:
                winreg.DeleteValue(key, name)

# Register on folder backgrounds (right-clicking empty space inside an open folder)
# and on folder items themselves (right-clicking a folder icon in Explorer).
_SHELL_PATHS = (
    rf"Software\Classes\Directory\background\shell\{MENU_KEY_NAME}",
    rf"Software\Classes\Directory\shell\{MENU_KEY_NAME}",
)


def resolve_chatcode_executable(explicit: str | Path | None = None) -> Path:
    """Find the installed chatcode.exe executable on PATH or in standard uv/Python script folders."""
    if explicit is not None:
        candidate = Path(explicit).expanduser().resolve()
        if candidate.is_file():
            return candidate

    home = Path.home()
    candidates: list[Path] = [
        home / ".local" / "bin" / "chatcode.exe",
        Path(sys.executable).resolve().parent / "chatcode.exe",
    ]
    found = shutil.which("chatcode")
    if found:
        candidates.append(Path(found).resolve())

    for candidate in candidates:
        if candidate.is_file() and candidate.suffix.lower() == ".exe":
            return candidate

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    return (home / ".local" / "bin" / "chatcode.exe").resolve()


def ensure_icon_file(data_dir: Path, source_png: Path | None = None) -> Path:
    """Create a Windows .ico file in data_dir from the bundled extension PNG (or fallback art)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    icon_path = data_dir / ICON_FILENAME

    if source_png is None:
        repo_png = Path(__file__).resolve().parents[2] / "chrome-extension" / "icons" / "icon128.png"
        if repo_png.is_file():
            source_png = repo_png

    try:
        from PIL import Image, ImageDraw

        if source_png is not None and source_png.is_file():
            with Image.open(source_png) as img:
                rgba = img.convert("RGBA")
                rgba.save(icon_path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
                return icon_path

        # Self-contained fallback icon when installed outside the repo tree (e.g. uv tool wheel).
        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((4, 4, size - 5, size - 5), radius=14, fill=(17, 24, 39, 255), outline=(56, 189, 248, 255), width=4)
        draw.line([(20, 22), (32, 32), (20, 42)], fill=(56, 189, 248, 255), width=5)
        draw.line([(35, 42), (46, 42)], fill=(125, 211, 252, 255), width=5)
        img.save(icon_path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
        return icon_path
    except Exception:
        # Minimal valid 16x16 32-bit RGBA ICO fallback if Pillow is unavailable.
        _write_minimal_ico(icon_path)
        return icon_path


def _write_minimal_ico(icon_path: Path) -> None:
    w, h = 16, 16
    pixels = bytearray()
    for y in range(h):
        for x in range(w):
            border = x in (0, w - 1) or y in (0, h - 1)
            if border:
                pixels.extend((248, 189, 56, 255))  # BGRA cyan-blue border
            else:
                pixels.extend((39, 24, 17, 255))    # BGRA dark slate fill
    and_mask = bytes(((w + 31) // 32) * 4 * h)
    dib_header = struct.pack("<IIIHHIIIIII", 40, w, h * 2, 1, 32, 0, len(pixels) + len(and_mask), 0, 0, 0, 0)
    image_data = dib_header + bytes(pixels) + and_mask
    ico_header = struct.pack("<HHH", 0, 1, 1)
    dir_entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(image_data), 6 + 16)
    icon_path.write_bytes(ico_header + dir_entry + image_data)


def build_launch_command(exe_path: Path) -> str:
    """Return the Explorer shell command string that starts chatcode in the clicked folder (%V)."""
    # Windows Explorer replaces %V with the folder path without a trailing backslash.
    # Using --cwd "%V" avoids trailing-quote escaping bugs on drive roots like D:\.
    return f'"{exe_path}" --cwd "%V"'


def install_context_menu(data_dir: Path, exe_path: Path | None = None, *, label: str = MENU_LABEL) -> Path:
    """Register 'Open with chatcode' in the current user's Explorer folder context menus."""
    if winreg is None:  # pragma: no cover
        raise RuntimeError("Windows Explorer context menu is only supported on Windows.")

    resolved_exe = resolve_chatcode_executable(exe_path)
    icon_path = ensure_icon_file(data_dir)
    command = build_launch_command(resolved_exe)
    set_admin_launch(resolved_exe, True)

    for subkey in _SHELL_PATHS:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, label)
            winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, str(icon_path))
            winreg.SetValueEx(key, "HasLUAShield", 0, winreg.REG_SZ, "")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, rf"{subkey}\command", 0, winreg.KEY_WRITE) as cmd_key:
            winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, command)

    return resolved_exe


def uninstall_context_menu(data_dir: Path | None = None) -> bool:
    """Remove the 'Open with chatcode' Explorer context menu entries if present."""
    if winreg is None:  # pragma: no cover
        return False

    removed_any = False
    executables = set()
    for subkey in _SHELL_PATHS:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{subkey}\command") as key:
                command, _ = winreg.QueryValueEx(key, "")
                if command.startswith('"'):
                    executables.add(Path(command.split('"', 2)[1]))
        except FileNotFoundError:
            pass
        for leaf in (rf"{subkey}\command", subkey):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, leaf)
                removed_any = True
            except FileNotFoundError:
                pass

    for executable in executables:
        set_admin_launch(executable, False)

    if data_dir is not None:
        icon_path = data_dir / ICON_FILENAME
        try:
            icon_path.unlink()
        except FileNotFoundError:
            pass

    return removed_any
