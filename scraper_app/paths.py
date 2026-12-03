# -*- coding: utf-8 -*-
"""Где хранить данные приложения (не рядом с .exe — папка может быть только для чтения)."""
import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def program_dir() -> Path:
    """Папка, в которой лежит программа (.exe или корень проекта) — сюда пишем профиль Chrome и явный .bat."""
    if os.environ.get("AVITO_SCRAPER_HOME"):
        return Path(os.environ["AVITO_SCRAPER_HOME"])
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


PORTABLE_BAT = "AvitoScraper-профиль-рядом.bat"
PORTABLE_DIR_NAME = "AvitoScraper_данные"


def _legacy_portable_root() -> Path | None:
    """Каталог данных, созданный старой portable-схемой: <папка программы>/AvitoScraper_данные."""
    p = program_dir() / PORTABLE_DIR_NAME
    return p if p.is_dir() and not os.environ.get("AVITO_SCRAPER_HOME") else None


def portable_mode() -> bool:
    """Пользователь выбрал хранить профиль Chrome рядом с программой (создан .bat-маркер)."""
    return (program_dir() / PORTABLE_BAT).exists()


def app_root() -> Path:
    """Корень данных: рядом с программой в portable-режиме, иначе в LOCALAPPDATA."""
    if os.environ.get("AVITO_SCRAPER_HOME"):
        root = Path(os.environ["AVITO_SCRAPER_HOME"])
    elif portable_mode():
        root = program_dir() / PORTABLE_DIR_NAME
    elif _legacy_portable_root() is not None:
        root = _legacy_portable_root()  # ранее включённый portable-режим: заново маркер не нужен
    elif sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AvitoScraper"
    else:
        root = Path.home() / ".avito_scraper"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        # нет прав писать рядом — откатываемся в LOCALAPPDATA
        root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AvitoScraper"
        root.mkdir(parents=True, exist_ok=True)
    return root


def chrome_profile_dir() -> Path:
    """Профиль Chrome программы: cookies, логины, пароли, история, закладки — всё между запусками."""
    p = app_root() / "chrome_profile"
    p.mkdir(parents=True, exist_ok=True)
    return p


def profile_dir() -> Path:
    return chrome_profile_dir()


def set_portable(enable: bool) -> Path:
    """Включить/выключить хранение профиля рядом с программой. Действует после перезапуска."""
    bat = program_dir() / PORTABLE_BAT
    if enable:
        bat.write_text("", encoding="utf-8")
    else:
        bat.unlink(missing_ok=True)
    return program_dir()


def runs_dir() -> Path:
    p = app_root() / "runs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def logs_dir() -> Path:
    p = app_root() / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def ui_dir() -> Path:
    """Папка со статикой интерфейса (в собранном .exe распакована PyInstaller'ом во _MEIPASS)."""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS")) / "ui"
    return Path(__file__).parent / "ui"
