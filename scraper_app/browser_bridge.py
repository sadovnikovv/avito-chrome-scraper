# -*- coding: utf-8 -*-
"""Единая точка доступа к окну Chrome программы — используется и веб-сервером, и сборщиком."""
import threading

from . import chrome_driver

_lock = threading.RLock()
import time
_driver = None
_proc = None


def get() -> chrome_driver.Chrome:
    """Открыть (или переиспользовать) Chrome программы и подключиться к нему."""
    global _driver, _proc
    with _lock:
        if _driver is not None and _driver.driver is not None:
            try:
                _ = _driver.driver.current_url  # упадёт, если окно закрыто — переподключимся
                if chrome_driver.debug_alive():
                    return _driver
            except Exception:
                pass
            _driver = None
        _proc = chrome_driver.ensure_chrome()
        _driver = chrome_driver.Chrome().attach()
        return _driver


UI_PREFIX = "127.0.0.1"


APP_PATH = "/?token="  # окно программы: http://127.0.0.1:<порт>/?token=...
AVITO_START_PATHS = ("", "moskva", "rossiya", "moskva_i_mo")


def _is_ui(url: str) -> bool:
    """Любая вкладка окна программы (любого запущенного сервера), не только текущего порта."""
    return "127.0.0.1:" in url and APP_PATH in url


def _is_avito_start(u: str) -> bool:
    from urllib.parse import urlparse as _up
    p = _up(u)
    return p.netloc.endswith("avito.ru") and p.path.strip("/") in AVITO_START_PATHS and not p.query


# Начало ссылки на форму входа Авито; на главной без входа Авито сам подставляет #login?authsrc=h
AVITO_START = "https://www.avito.ru/#login"


def _is_avito(url: str) -> bool:
    return "avito.ru" in url and not _is_ui(url)


def arrange_tabs(ch, search_url: str | None = None) -> str | None:
    """В окне остаются две вкладки: [Окно программы] | [поиск Авито].

    Программа — самая левая. Поиск Авито — одна: та, с которой работает сбор
    (или последняя активная вкладка Авито), дубли Авито закрываются.
    Возвращает URL вкладки поиска.
    """
    from . import server
    from urllib.parse import urlparse
    ui = server.ui_url()
    tabs = ch.tabs()
    avito_tabs = [t for t in tabs if _is_avito(t["url"])]
    chosen = None
    if search_url:
        chosen = next((t for t in avito_tabs if t["url"] == search_url), None)
    if chosen is None and avito_tabs:
        act = next((t for t in avito_tabs if t["active"]), None)
        chosen = act or avito_tabs[0]
    # 1) программа — первой и активной
    if not ch.find_tab(ui):
        ch.new_tab(ui, first=True)
    else:
        ch._activate_leftmost_ui()
    # 2) Авито: одна вкладка, сразу после программы
    if chosen is None:
        return None
    keep = chosen["id"]
    for t in avito_tabs:
        if t["id"] != keep:
            ch._close_tab(t["id"])
    ch._move_tab_after_ui(keep)
    return chosen["url"]


def ensure_ui_tab(ch, url: str) -> bool:
    """Ровно одна вкладка программы: есть (на любом порту) — перейти/обновить адрес, нет — открыть."""
    ui = [t for t in ch.tabs() if _is_ui(t["url"])]
    if ui:
        if ui[0]["url"] != url:
            from urllib.parse import urlparse as _up
            if _up(ui[0]["url"]).port != _up(url).port:  # старый порт: новый сервер живёт на другом
                import requests
                try:
                    requests.get(f"http://127.0.0.1:{chrome_driver.DEBUG_PORT}/json/close/{ui[0]['id']}", timeout=3)
                except Exception:
                    pass
                return ch.new_tab(url)
        return True
    return ch.new_tab(url)


def open_avito() -> chrome_driver.Chrome:
    """Кнопка «Открыть браузер»: [Окно программы] | [Авито — форма входа/поиск].

    Ничего не пересоздаёт без нужды: лишние вкладки Авито только закрываются,
    существующая переводится на форму входа или на заданный адрес.
    """
    with _lock:
        ch = get()
        try:
            ch.close_intro_tabs()
            from . import server
            ensure_ui_tab(ch, server.ui_url())
            avito = [t for t in ch.tabs() if _is_avito(t["url"])]
            for extra in avito[1:]:
                ch._close_tab(extra["id"])
            # вкладку программы — одна; помимо нужной закрываем только такие же «окна программы»
            ui_tabs = [t for t in ch.tabs() if _is_ui(t["url"])]
            want = next((t for t in ui_tabs if t["url"] == server.ui_url()), ui_tabs[-1] if ui_tabs else None)
            for t in ui_tabs:
                if want and t["id"] != want["id"]:
                    ch._close_tab(t["id"])
            if not avito:
                ch.ensure_tab(AVITO_START)
            else:
                tab = avito[0]
                if _is_avito_start(tab["url"]) and "#login" not in tab["url"]:
                    # не входил: показать форму входа (при входе Авито сохранит куки в профиль программы)
                    ch.find_tab(tab["url"])
                    ch.driver.get(AVITO_START)
            # одна вкладка программы: лишние «окна» (в т.ч. от старых запусков) закрываем
            ui_tabs = [t for t in ch.tabs() if _is_ui(t["url"])]
            keep = next((t for t in ui_tabs if t["url"] == server.ui_url()), ui_tabs[0] if ui_tabs else None)
            for t in ui_tabs:
                if keep and t["id"] != keep["id"]:
                    ch._close_tab(t["id"])
            ch.find_tab(server.ui_url())
        except Exception:
            pass
        return ch


def open_ui_tab(url: str) -> bool:
    """При старте программы: одна вкладка программы в начале ряда, в фокусе. Дубли закрываются."""
    with _lock:
        ch = get()
        try:
            ui_tabs = [t for t in ch._targets() if "127.0.0.1" in t["url"]]
            cur = next((t for t in ui_tabs if t["url"] == url), ui_tabs[0] if ui_tabs else None)
            if not cur:
                return ch.new_tab(url)
            need_new = cur["url"] != url
            if need_new:
                # открываем актуальную вкладку, затем закрываем все старые (включая устаревшую)
                ch.find_tab(cur["url"])
                if not ch.new_tab(url):
                    return False
                time.sleep(0.6)
                for t in ch._targets():
                    if "127.0.0.1" in t["url"] and t["url"] != url:
                        ch._close_tab(t["id"])
                return True
            for t in ui_tabs:
                if t["id"] != cur["id"]:
                    ch._close_tab(t["id"])
            ch.find_tab(url)
            return True
        except Exception:
            return False


def is_alive() -> bool:
    return chrome_driver.debug_alive()
