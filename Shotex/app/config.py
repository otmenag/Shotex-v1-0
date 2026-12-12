"""Конфигурация Shotex: пути, порты, лимиты."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from app import APP_NAME, __version__ as APP_VERSION

# ---------------------------------------------------------------- сеть
HOST = "127.0.0.1"
PORT = 8765

# Поменяйте на адрес вашего репозитория — он открывается по клику на «Оцените нас на GitHub!»
GITHUB_URL = "https://github.com/your-name/Shotex"

FROZEN = bool(getattr(sys, "frozen", False))


def resource_path(rel: str) -> Path:
    """Путь к ресурсу и в разработке, и внутри собранного PyInstaller-exe."""
    base = getattr(sys, "_MEIPASS", None)
    root = Path(base) if base else Path(__file__).resolve().parent.parent
    return root / rel


def _home_dir() -> Path:
    custom = os.environ.get("SHOTEX_HOME")
    if custom:
        return Path(custom)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Shotex"
    return Path.home() / ".shotex"


HOME_DIR = _home_dir()                  # %LOCALAPPDATA%\Shotex
DATA_DIR = HOME_DIR / "data"
DB_PATH = DATA_DIR / "shotex.db"
WORKSPACE_DIR = DATA_DIR / "workspaces"
LOG_DIR = DATA_DIR / "logs"
WEBVIEW_DIR = DATA_DIR / "webview"
WEB_DIR = resource_path("web")

# ---------------------------------------------------------------- лимиты
MAX_PROFILE_IMAGE = 4_000_000           # символов base64 для аватара/баннера/фона
MAX_THUMB = 120_000                     # миниатюра вложения
MAX_ATTACH_BYTES = 12 * 1024 * 1024     # размер вложения (после base64 -> bytes)
MAX_ATTACH_TEXT = 60_000                # символов текста из документа
MAX_FILE_BYTES = 2 * 1024 * 1024        # файл рабочего пространства
HISTORY_CHAR_CAP = 60_000               # контекст, отправляемый модели

APP_TITLE = f"{APP_NAME} {APP_VERSION}"


def ensure_dirs() -> None:
    for d in (HOME_DIR, DATA_DIR, WORKSPACE_DIR, LOG_DIR, WEBVIEW_DIR):
        d.mkdir(parents=True, exist_ok=True)
