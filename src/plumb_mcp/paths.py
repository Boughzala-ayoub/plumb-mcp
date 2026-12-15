"""Plumb's per-OS default paths. Stdlib only. PLUMB_BLENDER, PLUMB_USER_RESOURCES and PLUMB_SCRATCH_DIR override
them where they are used; scripts/setup.ps1 and scripts/setup.sh install to the same places.
"""
import os
import sys
from pathlib import Path

BLENDER_VERSION = "5.2.5"


def plumb_home():
    """%LOCALAPPDATA%\\plumb, ~/Library/Application Support/plumb or ${XDG_DATA_HOME:-~/.local/share}/plumb."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "plumb"


def default_blender_path():
    # One build per OS: blender.org publishes 5.2.5 for macOS on arm64 only (Intel support ended with 4.5), so an
    # x86_64 Python under Rosetta must look for the arm64 app too.
    plat, exe = {"win32": ("windows-x64", "blender.exe"),
                 "darwin": ("macos-arm64", "Blender.app/Contents/MacOS/Blender")}.get(sys.platform,
                                                                                     ("linux-x64", "blender"))
    return plumb_home() / "blender" / f"blender-{BLENDER_VERSION}-{plat}" / exe


def default_user_resources():
    return plumb_home() / "blender_user"


def default_scratch_dir():
    return plumb_home() / "scratch"
