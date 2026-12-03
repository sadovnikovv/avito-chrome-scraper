# -*- coding: utf-8 -*-
"""Единая точка доступа к окну Chrome программы — используется и веб-сервером, и сборщиком."""
import threading

from . import chrome_driver

_lock = threading.RLock()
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


def _is_ui(url: str) -> bool:
    return UI_PREFIX in url


def _is_avito(url: str) -> bool:
    return "avito.ru" in url and not _is_ui(url)


def arrange_tabs(ch, search_url: str | None = None) -> str | None:
    """В окне остаются две вкладки: [Окно программы] | [поиск Авито].

    Программа — самая левая. Поиск Авито — одна: та, с которой работает сбор
    (или последняя активная вкладка Авито), дубли Авито закрываются.
    Возвращает URL вкладки поиска.
    """
    from . import server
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
    """Ровно одна вкладка программы: есть — перейти к ней, нет — открыть новую слева."""
    if ch.find_tab(url):
        return True
    return ch.new_tab(url, first=True)


def open_avito() -> chrome_driver.Chrome:
    """Кнопка «Открыть браузер»: Chrome программы, одна вкладка программы + одна вкладка поиска Авито.

    Порядок [поиск Авито] | [окно программы] задаёт Chrome (новая вкладка всегда справа);
    вкладку программы только дублируем «одна», а фокус оставляем на ней.
    """
    with _lock:
        ch = get()
        try:
            ch.close_intro_tabs()
            from . import server
            ensure_ui_tab(ch, server.ui_url())
            if not any(_is_avito(u) for u in ch.urls):
                ch.ensure_tab(chrome_driver.START_URL + "all/zapchasti_i_aksessuary?q=АКПП+L200")
            # убрать возможные дубли: одна вкладка программы и одна Авито
            tabs = ch.tabs()
            seen_ui = False
            seen_av = False
            for t in list(tabs):
                if "127.0.0.1" in t["url"]:
                    if seen_ui:
                        ch._close_tab(t["id"])
                    seen_ui = True
                elif _is_avito(t["url"]):
                    if seen_av:
                        ch._close_tab(t["id"])
                    seen_av = True
            ch.find_tab(server.ui_url())
        except Exception:
            pass
        return ch


def open_ui_tab(url: str) -> bool:
    """При старте программы: одна вкладка программы в начале ряда, в фокусе. Дубли закрываются."""
    with _lock:
        ch = get()
        try:
            tabs = ch.tabs()
            ui_tabs = [t for t in tabs if "127.0.0.1" in t["url"]]
            if not ui_tabs:
                ch.new_tab(url, first=True)
            else:
                keep = ui_tabs[-1]["id"]
                for t in ui_tabs[:-1]:
                    ch._close_tab(t["id"])
                ch.find_tab(url)
            return True
        except Exception:
            return False


def is_alive() -> bool:
    return chrome_driver.debug_alive()
