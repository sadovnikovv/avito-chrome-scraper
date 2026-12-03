# -*- coding: utf-8 -*-
"""Наблюдатель: фиксирует ошибки работы программы в список для разбора (ничего не исправляет)."""
import json
import threading
import time
import traceback
from datetime import datetime

from .paths import app_root, logs_dir

_lock = threading.Lock()
_ISSUES = app_root() / "issues.jsonl"


def record(kind: str, title: str, detail: str = "", url: str = ""):
    """Добавить наблюдение: kind = error | warning | ui | action."""
    item = {"ts": datetime.now().isoformat(timespec="seconds"), "kind": kind,
            "title": str(title)[:300], "detail": str(detail)[:4000], "url": url}
    with _lock:
        try:
            with open(_ISSUES, "a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + chr(10))
        except Exception:
            pass


def record_exception(context: str, exc: BaseException, url: str = ""):
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    record("error", f"{context}: {type(exc).__name__}: {exc}", tb, url)


def list_issues(limit: int = 300) -> list:
    out = []
    try:
        for line in _ISSUES.read_text(encoding="utf-8").splitlines()[-limit:]:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except OSError:
        pass
    return out


_UI_ERRORS = []


def add_ui_error(e: dict):
    _UI_ERRORS.append(e)
    record("ui", f"JS: {e.get('message', '')[:200]}", json.dumps(e, ensure_ascii=False)[:2000],
           e.get("url", ""))


def ui_errors():
    return list(_UI_ERRORS)


# ---------------------------------------------------------------- сторож закрытия вкладок
_tab_log = []      # кто закрывал какие вкладки (cdp-запросы от нашей программы)
_stop_tabs = {}


def tab_closer():
    import traceback as _tb
    frames = _tb.extract_stack()[:-1]
    return " <- ".join(f"{f.name}:{f.lineno}" for f in frames[-3:-1])


def watch_tabs(interval: float = 1.0):
    """Фоновый сторож: фиксирует, какие вкладки Авито исчезли и кто их закрывал."""
    import requests
    last = {}
    while True:
        try:
            tabs = {t["id"]: t.get("url", "") for t in
                    requests.get("http://127.0.0.1:9222/json/list", timeout=2).json()
                    if t.get("type") == "page"}
            for tid, url in last.items():
                if tid not in tabs and "avito.ru" in url:
                    closer = _stop_tabs.pop(tid, "неизвестно (закрыл сам Chrome/пользователь?)")
                    record("warning", f"Закрыта вкладка Авито: {url[:150]}", f"кто: {closer}", url)
            for tid, url in tabs.items():
                if tid not in last and "avito.ru" in url:
                    record("action", f"Открыта вкладка Авито: {url[:150]}", "", url)
            last = tabs
        except Exception:
            pass
        time.sleep(interval)


def start_watcher():
    threading.Thread(target=watch_tabs, daemon=True).start()
