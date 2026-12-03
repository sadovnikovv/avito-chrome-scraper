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


def open_avito() -> chrome_driver.Chrome:
    """Кнопка «Открыть браузер»: Chrome программы + [Окно программы] | [Поиск Авито]."""
    with _lock:
        ch = get()
        try:
            ch.close_intro_tabs()
            from . import server
            start = (chrome_driver.START_URL + "all/zapchasti_i_aksessuary?q="
                     + "АКПП+L200")
            url = arrange_tabs(ch, None)
            if not url or (url.rstrip("/") in ("https://www.avito.ru", "https://www.avito.ru/moskva")):
                ch.find_tab(server.ui_url())  # новая вкладка Авито будет справа от программы
                ch.ensure_tab(start)
                arrange_tabs(ch, start)
            # вкладку программы — самой левой; пользователь её видит
            ch.find_tab(server.ui_url())
            ch._leftmost_self = True
            ch.move_ui_tab_first()
        except Exception:
            pass
        return ch


def open_ui_tab(url: str) -> bool:
    """Оставить в окне [Окно программы] | [поиск Авито], первая — программа, и показать её."""
    with _lock:
        ch = get()
        try:
            arrange_tabs(ch, None)
            ch.find_tab(url)
            ch.move_ui_tab_first()
            return True
        except Exception:
            return False


def is_alive() -> bool:
    return chrome_driver.debug_alive()
