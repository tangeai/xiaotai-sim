"""Writable paths for the source checkout and installed desktop application."""

import os
from pathlib import Path
import sys


def xiaotai_source_root() -> Path:
    return Path(__file__).resolve().parents[2] / "xiaotai"


def user_data_dir() -> Path:
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path.home() / "Library" / "Application Support"
    return base / "XiaoTai-Sim"
