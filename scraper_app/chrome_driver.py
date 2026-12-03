# -*- coding: utf-8 -*-
"""Работа с системным Google Chrome через remote debugging (подход как в extract_perplexity_passive.py).

Chrome запускается с постоянным профилем программы и --remote-debugging-port=9222.
Если уже запущен Chrome программы на этом порту — переиспользуем его, не закрывая.
Пользователь работает в обычном Chrome, сессия Авито сохраняется между запусками.
"""
import os
import re
import subprocess
from contextlib import contextmanager  # noqa: F401
import sys
import time
from pathlib import Path

import requests
from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.common.by import By

DEBUG_PORT = 9222
DEBUG_HOST = "127.0.0.1"
START_URL = "https://www.avito.ru/"
FAIL_FAST_LOAD_TIMEOUT = 8  # сек: сколько драйвер ждёт document.readyState перед освобождением
CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe"),
)
BLOCK_MARKERS = ("проблем с IP", "проблема с IP", "Доступ ограничен", "Пройти проверку",
                 "Запросы, похожие на ваши", "firewall")


class BlockedError(RuntimeError):
    pass


class StoppedError(RuntimeError):
    pass


def chrome_exe() -> str:
    for c in CANDIDATES:
        if Path(c).exists():
            return c
    raise RuntimeError("Google Chrome не найден. Установите Chrome и запустите программу снова.")


STEALTH_JS = """
(() => {
  try {
    Object.defineProperty(Navigator.prototype, 'webdriver', {get: () => undefined, configurable: true});
    if (!navigator.languages || navigator.languages.length === 0) {
      Object.defineProperty(Navigator.prototype, 'languages', {get: () => ['ru-RU', 'ru', 'en-US', 'en'], configurable: true});
    }
    window.chrome = window.chrome || {};
    window.chrome.runtime = window.chrome.runtime || {};
  } catch (e) {}
})();
"""


def _profile_dir() -> str:
    from .paths import chrome_profile_dir
    return str(chrome_profile_dir())


def debug_alive() -> bool:
    try:
        return requests.get(f"http://{DEBUG_HOST}:{DEBUG_PORT}/json/version", timeout=1).status_code == 200
    except Exception:
        return False


# Максимально «человечий» Chrome: тот же движок и профиль, что у обычного браузера,
# без флага автоматизации webdriver и с обычными подсказками/восстановлением сессии.
HUMAN_ARGS = [
    # только обычные флаги: неподдерживаемые (напр. --disable-blink-features=...) Chrome
    # помечает как «стабильность нарушена» и снимает защиту браузера
    "--start-maximized",
]


def _start_chrome() -> subprocess.Popen:
    """Всегда свой профиль: --user-data-dir обязателен, иначе Chrome возьмёт чужой."""
    args = [chrome_exe(),
            f"--remote-debugging-address={DEBUG_HOST}",
            f"--remote-debugging-port={DEBUG_PORT}",
            f"--user-data-dir={_profile_dir()}",
            *HUMAN_ARGS,
            START_URL]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)


def wait_chrome(timeout: int = 40) -> bool:
    """Ждать, пока Chrome программы поднимет отладочный порт."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if debug_alive():
            return True
        time.sleep(0.3)
    return False


def _tasklist() -> dict[int, str]:
    """{pid: командная строка} для всех chrome.exe (через WMI, CPython 3.12+)."""
    import ctypes
    out = ""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
             "ForEach-Object { $_.ProcessId.ToString() + '|' + $_.CommandLine }"],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout or ""
    except Exception:
        return {}
    procs = {}
    for line in out.splitlines():
        if "|" in line:
            pid, cmd = line.split("|", 1)
            try:
                procs[int(pid.strip())] = cmd.strip()
            except ValueError:
                pass
    return procs


def _user_data_dir_of(cmd: str) -> str | None:
    import shlex
    try:
        for part in shlex.split(cmd, posix=False):
            if part.startswith("--user-data-dir="):
                return part.split("=", 1)[1].strip('"').rstrip("/" + chr(92))
    except Exception:
        pass
    return None


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def our_chrome_is_running() -> bool:
    """Запущен ли Chrome программы (главный процесс с нашим --user-data-dir)."""
    target = _norm(_profile_dir())
    return any(ud and _norm(ud) == target for ud in map(_user_data_dir_of, _tasklist().values()))


def other_chrome_running() -> bool:
    """Открыт ли на машине чуждый Chrome: он перехватит запуск и подставит свой профиль."""
    procs = _tasklist()
    if not procs:
        return False
    target = _norm(_profile_dir())
    return any(not ud or _norm(ud) != target for ud in map(_user_data_dir_of, procs.values()))


def terminate_chrome():
    """Закрыть Chrome ПРОГРАММЫ, чтобы профиль (вход, cookies, история, сессия) записался на диск.

    Сначала главному процессу посылаем нормальное закрытие (WM_CLOSE): Chrome дописывает профиль
    и выходит. Дочерние процессы завершаются сами. Чужие Chrome не трогаются.
    Если за 15 с не вышли — добиваем (профиль к этому моменту уже записан).
    """
    procs = _tasklist()
    if not procs:
        return
    target = _norm(_profile_dir())
    our_root = [pid for pid, cmd in procs.items()
                if (ud := _user_data_dir_of(cmd)) and _norm(ud) == target]
    for pid in our_root:
        subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.time() + 15
    while time.time() < deadline and _tasklist():
        time.sleep(0.5)
    if _tasklist():
        subprocess.run(["taskkill", "/F", "/IM", "chrome.exe"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        time.sleep(1)


def close_program_chrome():
    """Закрыть окно Chrome программы при выходе из программы — так Chrome сохраняет сессию, cookies и историю.

    Используется /api/shutdown и закрытием окна-контроллера.
    """
    try:
        terminate_chrome()
    except Exception:
        pass


def ensure_chrome(open_start: bool = True) -> subprocess.Popen | None:
    """Правильный запуск Chrome для Selenium (local persistent profile + remote debugging).

    Ключевые правила Chrome:
      * `--user-data-dir` учитывается ТОЛЬКО у первого запущенного процесса Chrome. Если Chrome
        уже открыт с другим профилем, наш запуск лишь просит тот Chrome открыть вкладку —
        вход, cookies и история из профиля программы не загрузятся («новый аккаунт»);
      * поэтому: свой Chrome закрываем (профиль сохранится), а чужому — предлагаем закрыться.
    """
    if debug_alive():
        return None
    if other_chrome_running():
        raise RuntimeError(
            "Chrome уже открыт с другим профилем — он перехватит запуск, и вход/куки потеряются. "
            "Закройте все окна Chrome (включая в системном трее) и нажмите «Открыть браузер» снова.")
    if our_chrome_is_running():
        terminate_chrome()  # зависший без отладки наш Chrome — поднимем тот же профиль заново
    proc = _start_chrome()
    if not wait_chrome():
        raise RuntimeError("Chrome запустился, но отладочный порт 9222 не отвечает. "
                           "Закройте все окна Chrome и попробуйте снова.")
    return proc


class Chrome:
    """Подключение Selenium к уже запущенному Chrome программы."""

    def __init__(self):
        self.driver = None

    def attach(self):
        opt = ChromeOptions()
        opt.add_experimental_option("debuggerAddress", f"{DEBUG_HOST}:{DEBUG_PORT}")
        # Chrome уже запущен без --enable-automation (см. HUMAN_ARGS), эти опции при
        # подключении к работающему браузеру Chrome не принимает
        self.driver = webdriver.Chrome(options=opt)
        # ВАЖНО: page_load_timeout держит ВЕСЬ драйвер (одна HTTP-команда за раз). Авито тянет рекламу
        # десятками секунд — с большим таймаутом «Стоп» и статус ждут загрузку. Берём малый таймаут,
        # а тяжёлые переходы делаем через CDP (Page.navigate), где responseReadTimeout не влияет.
        self.driver.set_page_load_timeout(FAIL_FAST_LOAD_TIMEOUT)
        self.driver.implicitly_wait(4)
        # маскировка до выполнения скриптов страницы: нет navigator.webdriver, нормальные языки
        try:
            self.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": STEALTH_JS})
        except Exception:
            pass
        try:
            self.driver.execute_cdp_cmd("Page.setDownloadBehavior", {"behavior": "default"})
        except Exception:
            pass
        return self

    @property
    def urls(self) -> dict:
        try:
            return {t["url"]: t for t in requests.get(
                f"http://{DEBUG_HOST}:{DEBUG_PORT}/json/list", timeout=3).json() if t.get("type") == "page"}
        except Exception:
            return {}

    def search_tab_url(self) -> str | None:
        """URL вкладки поиска/выдачи Авито (по CDP, мгновенно): не вкладка программы,
        не главная и не отдельная карточка товара."""
        from urllib.parse import urlparse as _up
        act = None
        first = None
        for t in self.tabs():
            u = t["url"]
            if "avito.ru" not in u or "127.0.0.1" in u:
                continue
            path = _up(u).path.strip("/")
            if path in ("", "moskva", "rossiya", "moskva_i_mo") and not _up(u).query:
                continue  # главная/форма входа
            # карточка товара: путь из 3+ сегментов, последний с id (_\d+)
            if re.search(r"_\d{6,}$", path):
                continue
            if "q=" in u or "?" in u:
                if act is None and t.get("active"):
                    act = u
                first = first or u
        return act or first

    def find_avito_tab(self, current_url: str | None = None) -> bool:
        """Переключиться на вкладку Авито (лучше поиска текущей). Не открывает новых окон."""
        try:
            tabs = [t for t in requests.get(f"http://{DEBUG_HOST}:{DEBUG_PORT}/json/list", timeout=3).json()
                    if t.get("type") == "page" and "avito.ru" in (t.get("url") or "")]
        except Exception:
            tabs = []
        if not tabs:
            return False
        def score(t):
            u = t.get("url") or ""
            best = 2 if u == (current_url or "") else 0
            return (best, "?" in u, "/moskva" in u and "?" not in u)
        tabs.sort(key=score, reverse=True)
        target = tabs[0]
        try:
            for h in self.driver.window_handles:
                if self.driver.execute_cdp_cmd is not None:
                    pass
            # Selenium: переключаемся по URL через JS-список target id
            cur = self.driver.current_window_handle
            for h in self.driver.window_handles:
                self.driver.switch_to.window(h)
                if (self.driver.current_url or "").split("#")[0] == (target.get("url") or "").split("#")[0]:
                    return True
            for h in self.driver.window_handles:
                self.driver.switch_to.window(h)
                if "avito.ru" in (self.driver.current_url or ""):
                    return True
            self.driver.switch_to.window(cur)
        except Exception:
            pass
        return False

    # ------------------------------------------------------------ вкладки
    @property
    def _cdp_port(self) -> str:
        return f"http://{DEBUG_HOST}:{DEBUG_PORT}"

    def _targets(self) -> list[dict]:
        """Сырой список вкладок из CDP /json/list (включает webSocketDebuggerUrl)."""
        import requests
        try:
            return [t for t in requests.get(f"http://{DEBUG_HOST}:{DEBUG_PORT}/json/list", timeout=3).json()
                    if t.get("type") == "page"]
        except Exception:
            return []

    def tabs(self) -> list[dict]:
        """Вкладки окна в порядке слева направо (Selenium window_handles сохраняет порядок табов)."""
        try:
            targets = {t.get("id"): t.get("url") or "" for t in self._targets()}
        except Exception:
            targets = {}
        try:
            active = self.driver.current_window_handle
            handles = list(self.driver.window_handles)
        except Exception:
            return [{"id": k, "url": u, "order": i, "active": False} for i, (k, u) in enumerate(targets.items())]
        pages = []
        for i, h in enumerate(handles):
            pages.append({"id": h, "url": targets.get(h, ""), "order": i, "active": h == active})
        for k, u in targets.items():
            if k not in handles:
                pages.append({"id": k, "url": u, "order": len(pages), "active": False})
        return pages

    def find_tab(self, url: str) -> bool:
        """Переключиться на вкладку с этим адресом — точное совпадение в приоритете."""
        import requests
        try:
            tabs = self.tabs()
            cands = [t for t in tabs if t["url"] == url] or [t for t in tabs if t["url"].startswith(url)]
            if not cands:
                return False
            tab = cands[0]
            requests.get(f"{self._cdp_port}/json/activate/{tab['id']}", timeout=3)
            try:
                self.driver.switch_to.window(tab["id"])
            except Exception:
                pass
            return True
        except Exception:
            return False

    def new_tab(self, url: str, first: bool = False) -> bool:
        if first:
            return self._new_tab_leftmost(url)
        try:
            self.driver.switch_to.new_window("tab")
            self.driver.get(url)
            return True
        except Exception:
            return False

    def _new_tab_leftmost(self, url: str) -> bool:
        """Новая вкладка — самой левой (программа должна быть первой)."""
        import requests
        try:
            before = {x["id"] for x in self.tabs()}
            try:
                self.driver.switch_to.new_window("tab")
            except Exception:
                pass
            time.sleep(0.5)
            after = [x for x in self.tabs() if x["id"] not in before and x["order"] >= 0]
            if not after:
                return False
            new_id = after[0]["id"]
            first_id = self.tabs()[0]["id"]
            if new_id != first_id:
                requests.get(f"{self._cdp_port}/json/activate/{new_id}", timeout=3)
                for _ in range(20):
                    try:
                        self.driver.switch_to.window(new_id)
                        break
                    except Exception:
                        time.sleep(0.1)
                try:
                    self.driver.execute_cdp_cmd("Page.setDownloadBehavior", {"behavior": "default"})
                except Exception:
                    pass
                self.driver.get(url)
            else:
                self.driver.get(url)
            return True
        except Exception:
            return False

    def close_other_avito_tabs(self, keep_id, what: str = "вкладку"):
        """Оставить одну вкладку Авито — ту, с которой работает сбор; дубли закрыть."""
        import requests
        for tab in self.tabs():
            u = tab["url"]
            if tab["id"] == keep_id or "127.0.0.1" in u:
                continue
            if "avito.ru" not in u and not u.startswith("chrome://"):
                continue
            try:
                requests.get(f"{self._cdp_port}/json/close/{tab['id']}", timeout=3)
            except Exception:
                pass

    def ensure_tab(self, url: str, first: bool = False) -> bool:
        """Вкладка уже открыта — ничего не делаем; иначе открываем новую."""
        if self.find_tab(url):
            return True
        return self.new_tab(url, first=first)

    def move_ui_tab_first(self) -> bool:
        """НЕ используется: Chrome не умеет переставлять вкладки, а пересоздание закрывало
        пользовательские вкладки. Оставлено заглушкой, чтобы старые вызовы ничего не ломали."""
        return False

    def _reset_to_first(self, url: str):
        """Оставить/сделать единственную вкладку с адресом url."""
        try:
            if not self.driver.window_handles:
                return False
            self.driver.switch_to.window(self.driver.window_handles[0])
            self.driver.get(url)
            return True
        except Exception:
            return False

    def _activate_leftmost_ui(self):
        """Фокус на вкладку окна программы, без закрытия чужих вкладок."""
        import requests
        ui = next((t for t in self.tabs() if "127.0.0.1" in t["url"]), None)
        if ui:
            try:
                requests.get(f"{self._cdp_port}/json/activate/{ui['id']}", timeout=3)
            except Exception:
                pass

    def _close_tab(self, tab_id):
        """Закрыть вкладку по id. Если активна — сначала переключаемся на другую, потом закрываем."""
        import requests
        try:
            if tab_id == self.driver.current_window_handle:
                others = [h for h in self.driver.window_handles if h != tab_id]
                if others:
                    try:
                        self.driver.switch_to.window(others[0])
                    except Exception:
                        pass
            r = requests.get(f"{self._cdp_port}/json/close/{tab_id}", timeout=5)
            return r.status_code == 200
        except Exception:
            return False

    def close_intro_tabs(self):
        """Закрыть приветственную/пустую вкладку нового профиля Chrome."""
        try:
            for h in list(self.driver.window_handles):
                self.driver.switch_to.window(h)
                if (self.driver.current_url or "").startswith(("chrome://intro", "chrome://newtab")):
                    self.driver.close()
            if self.driver.window_handles:
                self.driver.switch_to.window(self.driver.window_handles[0])
        except Exception:
            pass

    # ------------------------------------------------------------ действия
    def goto(self, url: str, attempts: int = 3, stop_check=None):
        last = None
        for _ in range(attempts):
            try:
                self.driver.get(url)
                return
            except Exception as e:  # таймауты загрузки — не повод падать
                last = e
                try:
                    self.driver.execute_script("window.stop()")
                except Exception:
                    pass
                human_sleep(2, 4, stop_check)
        raise last

    def scroll(self, stop_check=None, n=None):
        import random
        for _ in range(n or random.randint(2, 4)):
            self.driver.execute_script(f"window.scrollBy(0, {random.randint(500, 900)});")
            human_sleep(0.6, 1.6, stop_check)

    def page_source(self) -> str:
        try:
            return self.driver.page_source
        except Exception:
            return ""

    def navigate(self, url: str):
        """Переход по ссылке через CDP: команда возвращается сразу, загрузка идёт в браузере.

        Так драйвер не занят на 40+ секунд рекламой Авито, и «Стоп» срабатывает мгновенно.
        """
        try:
            self.driver.execute_cdp_cmd("Page.navigate", {"url": url})
            return True
        except Exception:
            return False

    def find_tab_id(self, url: str) -> str | None:
        """Target id вкладки по точному адресу (без Selenium)."""
        for t in self._targets():
            if (t.get("url") or "") == url:
                return t["id"]
        return None

    def duplicate_current_tab(self, keep_url: str | None = None) -> str | None:
        """Открыть в новой вкладке КОПИЮ текущей страницы. Возвращает target id копии (или None).

        Вкладка пользователя не меняется (остаётся на своём адресе). Возвращает успех.
        """
        import requests
        src_url = keep_url or self.current_page_url()
        if not src_url:
            return None
        src = next((t for t in self._targets() if (t.get("url") or "") == src_url), None)
        if src:
            for _ in range(10):
                try:
                    requests.get(f"{self._cdp_port}/json/activate/{src['id']}", timeout=3)
                    self.driver.switch_to.window(src["id"])
                except Exception:
                    pass
                if (self._ws_tab() or {}).get("id") == src["id"]:
                    break
                time.sleep(0.2)
            time.sleep(0.4)
        before = {t["id"] for t in self._targets()}
        try:
            self.driver.switch_to.new_window("tab")
        except Exception:
            return None
        # Новая вкладка должна ОТКРЫТЬ ТУ ЖЕ страницу (копия). Иначе Selenium сам откроет
        # в ней about:blank и сразу закроет её — WebSocket-переход в такую вкладку пропадает.
        new_t = None
        for _ in range(60):
            for t in self._targets():
                if t["id"] not in before and (t.get("url") or "") == src_url:
                    new_t = t
                    break
            if new_t:
                break
            time.sleep(0.1)
        if not new_t:  # Chrome ещё не догрузил адрес — берём новую пустую и переходим сами
            for _ in range(40):
                cand = [t for t in self._targets() if t["id"] not in before]
                if cand:
                    new_t = cand[0]
                    break
                time.sleep(0.1)
        if not new_t:
            return None
        if not (new_t.get("url") or "").startswith(("about:blank", "chrome://newtab")) and new_t.get("url") != src_url:
            return new_t["id"]
        self._ws_send(new_t["webSocketDebuggerUrl"], "Page.navigate", {"url": src_url}, wait_result=False)
        try:
            self.driver.switch_to.window(new_t["id"])
        except Exception:
            pass
        time.sleep(1.5)
        return new_t["id"]

    def navigate_tab(self, tab_id: str, url: str, stop_check=None, timeout: float = 30.0) -> bool:
        """CDP-переход ИМЕННО в указанной (рабочей) вкладке, даже если активна другая."""
        tab = next((t for t in self._targets() if t["id"] == tab_id), None)
        if not tab:
            return False
        ws_url = tab["webSocketDebuggerUrl"]
        self._ws_send(ws_url, "Page.navigate", {"url": url}, wait_result=False)
        end = time.time() + timeout
        while time.time() < end:
            if stop_check and stop_check():
                raise StoppedError("остановлено пользователем")
            try:
                v = self.eval_in_tab(tab_id, "document.readyState + '|' + document.querySelectorAll('[data-marker=\"item\"]').length") or ""
            except Exception:
                v = ""
            state, _, cnt = v.partition("|")
            if state == "complete" and cnt.isdigit() and int(cnt) > 0:
                return True
            time.sleep(0.3)
        return False

    def navigate_to_current(self, url: str, stop_check=None, timeout: float = 30.0) -> bool:
        """CDP-переход в активной (рабочей) вкладке — вкладка пользователя не тронута."""
        tab = self._ws_tab() or {}
        ws_url = tab.get("webSocketDebuggerUrl")
        if not ws_url:
            return False
        try:
            self._ws_send(ws_url, "Page.navigate", {"url": url}, wait_result=False)
        except Exception:
            return False
        end = time.time() + timeout
        last = time.time()
        while time.time() < end:
            if stop_check and stop_check():
                raise StoppedError("остановлено пользователем")
            try:
                val = self._ws_send(ws_url, "Runtime.evaluate", {
                    "expression": "document.readyState + '|' + document.querySelectorAll('[data-marker=\"item\"]').length",
                    "returnByValue": True}) or {}
                v = ((val.get("result") or {}).get("value")) or ""
            except Exception:
                v = ""
            state, _, cnt = v.partition("|")
            if state == "complete" and cnt.isdigit() and int(cnt) > 0:
                return True
            time.sleep(0.3)
        return False

    def _ws_tab(self):
        """WebSocket URL текущей (активной) вкладки — для прямого CDP без Selenium."""
        raw = self._targets()
        order = {t["id"]: t for t in self.tabs()}
        active = [t for t in order.values() if t.get("active")]
        pick = active[0] if active else next((t for t in order.values() if "avito.ru" in t["url"]), None)
        if not pick:
            return None
        return next((r for r in raw if r.get("id") == pick["id"]), None)

    def _ws_send(self, ws_url: str, method: str, params: dict, wait_result: bool = True, timeout: float = 3.0):
        """Одна CDP-команда по WebSocket. Таймаут только на ОТПРАВКУ; результат получаем,
        пока браузер копит события (а не рвём соединение по 2 секундам)."""
        import json as _json
        from websocket import create_connection  # websocket-client (зависимость selenium)
        ws = create_connection(ws_url, timeout=1.0, enable_multithread=True)
        try:
            ws.send(_json.dumps({"id": 1, "method": method, "params": params}))
            if not wait_result:
                return None
            ws.settimeout(timeout)
            while True:
                try:
                    raw = ws.recv()
                except Exception:
                    return None
                msg = _json.loads(raw)
                if msg.get("id") == 1:
                    if "error" in msg:
                        raise RuntimeError(msg["error"].get("message", "CDP error"))
                    return msg.get("result")
        finally:
            try:
                ws.close()
            except Exception:
                pass

    def navigate_and_wait(self, url: str, stop_check=None, timeout: float = 30.0, idle: float = 1.5) -> bool:
        """Переход и ожидание страницы целиком через CDP (Selenium в это время свободен).

        Возвращает True, когда страница загрузилась и на ней появились карточки (или загрузка завершена).
        «Стоп» прерывает ожидание моментально.
        """
        import requests
        tab = self._ws_tab()
        if not tab:
            return False
        ws_url = tab.get("webSocketDebuggerUrl")
        if not ws_url:
            return False
        try:
            self._ws_send(ws_url, "Page.navigate", {"url": url}, wait_result=False)
        except Exception:
            return False
        end = time.time() + timeout
        last_change = time.time()
        prev = None
        consecutive_fail = 0
        while time.time() < end:
            if stop_check and stop_check():
                raise StoppedError("остановлено пользователем")
            if time.time() - last_change > idle and prev == "complete":
                return True
            try:
                rs = self._ws_send(ws_url, "Runtime.evaluate",
                                   {"expression": "(document.readyState || '') + '|' + document.querySelectorAll('[data-marker=\"item\"]').length",
                                    "returnByValue": True})
                val = ((rs or {}).get("result") or {}).get("value") or ""
            except Exception:
                val = ""
                consecutive_fail += 1
                if consecutive_fail >= 3:  # WebSocket/CDP недоступен — пусть страницу подождёт Selenium
                    return False
                time.sleep(0.3)
                continue
            consecutive_fail = 0
            if val != prev:
                prev = val
                last_change = time.time()
            state, _, cnt = (val or "||").partition("|")
            if state == "complete" and cnt.isdigit() and int(cnt) > 0 and time.time() - last_change > 0.4:
                return True
            time.sleep(0.3)
        return False

    def eval_js(self, expression: str, timeout: float = 10.0):
        """Выполнить JS на активной вкладке через CDP WebSocket — Selenium при этом свободен.

        `expression` — выражение или скрипт без завершающего return: «document.title» или
        «return document.title» (аргумент return приведётся к выражению).
        """
        expr = expression.strip()
        if expr.startswith("return "):
            expr = expr[7:].strip()
        tab = self._ws_tab()
        if not tab or not tab.get("webSocketDebuggerUrl"):
            raise RuntimeError("CDP недоступен")
        rs = self._ws_send(tab["webSocketDebuggerUrl"], "Runtime.evaluate",
                           {"expression": expr, "returnByValue": True, "awaitPromise": False},
                           timeout=timeout) or {}
        inner = rs.get("result") or {}
        if "exceptionDetails" in rs:
            raise RuntimeError(str(rs["exceptionDetails"].get("text"))[:200])
        return inner.get("value")

    def open_temp_tab(self, url: str) -> str | None:
        """Открыть временную вкладку для сбора (новая справа). Возвращает её target id."""
        before = {t["id"] for t in self._targets()}
        if not self.new_tab(url):
            return None
        for _ in range(20):
            new = [t for t in self._targets() if t["id"] not in before]
            if new:
                return new[0]["id"]
            time.sleep(0.1)
        return None

    def close_temp_tab(self, tab_id: str | None):
        if not tab_id:
            return
        try:
            self._ws_send(f"ws://{DEBUG_HOST}:{DEBUG_PORT}/devtools/page/{tab_id}", "Page.close", {})
        except Exception:
            pass
        self._close_tab(tab_id)

    def click_next_tab(self, tab_id: str) -> bool:
        """Клик «следующая страница» в указанной (рабочей) вкладке — даже если она не активна."""
        tab = next((t for t in self._targets() if t["id"] == tab_id), None)
        if not tab:
            return False
        js = ("(() => { const b = document.querySelector('[data-marker=\"pagination-button/nextPage\"]');"
              " if (!b) return false; b.click(); return true; })()")
        try:
            rs = self._ws_send(tab["webSocketDebuggerUrl"], "Runtime.evaluate",
                               {"expression": js, "returnByValue": True}) or {}
            return ((rs.get("result") or {}).get("value")) is True
        except Exception:
            return False

    def eval_in_tab(self, tab_id: str, expression: str):
        tab = next((t for t in self._targets() if t["id"] == tab_id), None)
        if not tab:
            return None
        rs = self._ws_send(tab["webSocketDebuggerUrl"], "Runtime.evaluate",
                           {"expression": expression, "returnByValue": True}) or {}
        return (rs.get("result") or {}).get("value")

    def click_next_page(self) -> bool:
        """Клик по «следующей странице» через CDP. Chrome сам делает переход и обновляет URL."""
        tab = self._ws_tab()
        if not tab or not tab.get("webSocketDebuggerUrl"):
            return False
        js = ("(() => { const b = document.querySelector('[data-marker=\"pagination-button/nextPage\"]');"
              " if (!b) return false; b.click(); return true; })()")
        try:
            return self.eval_js(js) is True
        except Exception:
            return False

    def current_page_url(self) -> str:
        try:
            tab = self._ws_tab()
            return (tab or {}).get("url") or ""
        except Exception:
            return ""

    def is_loading(self) -> bool:
        """Идёт ли загрузка страницы (не блокируется)."""
        try:
            return self.driver.execute_script("return document.readyState !== 'complete'") is True
        except Exception:
            return False

    def stop_loading(self):
        """Прервать текущую загрузку (реклама Авито иногда держит страницу минутами)."""
        try:
            self.driver.execute_cdp_cmd("Page.stopLoading", {})
        except Exception:
            pass
        try:
            self.driver.execute_script("window.stop();")
        except Exception:
            pass

    def _cards_present(self, rounds: int = 3) -> bool:
        """Есть ли карточки выдачи; не блокируется, если драйвер занят переходом (до 1.5 с)."""
        for _ in range(rounds):
            try:
                return bool(self.driver.find_elements(By.CSS_SELECTOR, '[data-marker="item"]'))
            except Exception:
                time.sleep(0.5)
        return False

    def is_blocked(self) -> bool:
        src = self.page_source()
        return any(m in src for m in BLOCK_MARKERS) and 'data-marker="item"' not in src

    def challenge_state(self) -> dict:
        try:
            return {"alive": True, "challenge": self.is_blocked(), "url": self.driver.current_url}
        except Exception:
            return {"alive": False, "challenge": False, "url": ""}

    def cookies_avito(self) -> dict:
        try:
            return {c["name"]: c["value"] for c in self.driver.get_cookies()
                    if "avito" in (c.get("domain") or "")}
        except Exception:
            return {}

    def wait_challenge_passed(self, stop_check=None, timeout: int = 600) -> bool:
        waited = 0
        while True:
            if not self.is_blocked():
                return True
            if stop_check and stop_check():
                raise StoppedError("остановлено пользователем")
            if waited >= timeout:
                return False
            time.sleep(1)
            waited += 1


def human_sleep(a=1.2, b=2.8, stop_check=None):
    import random
    end = time.time() + random.uniform(a, b)
    while time.time() < end:
        if stop_check and stop_check():
            raise StoppedError("остановлено пользователем")
        time.sleep(0.1)


CARD_JS = r"""
(() => Array.from(document.querySelectorAll('[data-marker="item"]')).map(card => {
  const t = card.querySelector('[data-marker="item-title"]');
  if (!t) return null;
  const a = (t.tagName === 'A' && t.href) ? t : t.querySelector('a[href]');
  if (!a || !a.href) return null;
  const p = card.querySelector('[itemprop="price"]') || card.querySelector('[data-marker="item-price"]');
  let geo = null, date = null;
  const m = card.querySelector('[data-marker="item-specific-info"]') || card.querySelector('[data-marker="item-date"]');
  if (m) {
    const leaf = Array.from(m.querySelectorAll('*')).filter(e => e.children.length === 0)
      .map(e => (e.textContent || '').trim()).filter(Boolean);
    if (leaf.length) geo = leaf[0];
    if (leaf.length > 1) date = leaf[leaf.length - 1];
  }
  return {href: a.href.split('?')[0], title: (a.title || a.textContent || '').trim(),
          price: p ? ((p.getAttribute('content') || p.textContent || '').trim()) : '', geo, date};
}).filter(Boolean))()
"""

NEXT_JS = ("""
(() => { const b = document.querySelector('[data-marker="pagination-button/nextPage"]');
  return !!b && !b.disabled && !(b.className || '').includes('disabled'); })()
""")


def _cards_from_raw(raw) -> list:
    out, seen = [], set()
    for r in raw or []:
        m = re.search(r"_(\d{5,})/?$", r.get("href") or "")
        if not m or m.group(1) in seen:
            continue
        aid = m.group(1)
        seen.add(aid)
        price = (r.get("price") or "").replace(" ", " ").strip()
        digits = re.sub(r"\D", "", price)
        out.append({"avito_id": aid, "title": r.get("title", ""), "price_raw": price,
                    "price_rub": int(digits) if digits else None, "url": r["href"],
                    "geo": r.get("geo"), "date_raw": r.get("date")})
    return out


def parse_listing_cards(driver) -> list:
    """Карточки выдачи -> [{avito_id, title, price_raw, price_rub, url, geo, date_raw}] (через Selenium)."""
    return _cards_from_raw(driver.execute_script("return " + CARD_JS))


def has_next_page(driver) -> bool:
    """Есть ли активная кнопка «следующая страница» (через Selenium)."""
    try:
        return bool(driver.execute_script("return " + NEXT_JS))
    except Exception:
        return False


def with_page(url: str, page: int) -> str:
    from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
    u = urlparse(url)
    q = {k: v for k, v in parse_qs(u.query, keep_blank_values=True).items() if k != "p"}
    if page > 1:
        q["p"] = [str(page)]
    return urlunparse(u._replace(query=urlencode(q, doseq=True)))


def extract_item(driver, url: str, stop_check=None) -> dict:
    """Карточка объявления из данных страницы Авито (window.__staticRouterHydrationData)."""
    from ._helpers import html_to_text, parse_date, MSK
    from datetime import datetime
    fetched_at = datetime.now(MSK).replace(microsecond=0).isoformat()
    rec = {"url": url, "fetched_at": fetched_at}
    import threading
    done = {"v": False}

    def nav():
        try:
            driver.get(url)
        except Exception:
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass
        done["v"] = True

    # переход — в РАБОЧЕЙ вкладке (по id), чтобы не менять вкладку пользователя
    if tab_id:
        try:
            driver.execute_cdp_cmd("Target.activateTarget", {"targetId": tab_id})
        except Exception:
            pass
        try:
            ws = f"ws://{DEBUG_HOST}:{DEBUG_PORT}/devtools/page/{tab_id}"
            from websocket import create_connection
            import json as _j
            c = create_connection(ws, timeout=3)
            c.send(_j.dumps({"id": 1, "method": "Page.navigate", "params": {"url": url}}))
            c.close()
        except Exception:
            try:
                driver.execute_cdp_cmd("Page.navigate", {"url": url})
            except Exception:
                pass
    else:
        try:
            driver.execute_cdp_cmd("Page.navigate", {"url": url})
        except Exception:
            th = threading.Thread(target=nav, daemon=True)
            th.start()
    human_sleep(0.6, 1.2, stop_check)
    data = None
    for attempt in range(20):  # до ~10 с
        if stop_check and stop_check():
            raise StoppedError("остановлено пользователем")
        try:
            data = driver.execute_script("return window.__staticRouterHydrationData || null")
        except Exception:
            data = None
        if data and (data.get("loaderData", {}) or {}).get("catalog-or-main-or-item"):
            break
        time.sleep(0.5)
    try:
        driver.execute_script("window.scrollBy(0, 700);")
    except Exception:
        pass
    body = driver.find_element(By.TAG_NAME, "body").text
    rec["page_title"] = driver.title
    try:
        src = driver.page_source
    except Exception:
        src = ""
    if data is None and any(m in src for m in BLOCK_MARKERS) and 'data-marker="item"' not in src:
        raise BlockedError("Авито ограничил доступ при открытии карточки — пройдите проверку в Chrome")
    if not data:
        rec["listing_status"] = "closed" if "Объявление закрыто" in body else "unknown"
        rec["fetch_status"] = "unavailable"
        rec["fetch_error"] = "на странице нет данных объявления"
        return rec
    try:
        ld = data["loaderData"]["catalog-or-main-or-item"]
        bi = ld["buyerItem"]
        item = bi["item"]
    except (KeyError, TypeError):
        rec["fetch_status"] = "error"
        rec["fetch_error"] = "нет buyerItem в данных страницы"
        return rec
    rec["title"] = item.get("title")
    fp = item.get("formattedPrice") or {}
    rec["price_raw"] = (fp.get("formatedString") or "").replace("\xa0", " ")
    rec["price_rub"] = item.get("price")
    rec["description"] = html_to_text(item.get("descriptionHtml") or item.get("description") or "")
    try:
        for b in driver.find_elements(By.XPATH, "//*[contains(text(),'Читать полностью') or contains(text(),'Читать далее')]"):
            if b.is_displayed():
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", b)
                time.sleep(0.4)
                b.click()
                time.sleep(1.2)
                body = driver.find_element(By.TAG_NAME, "body").text
                break
    except Exception:
        pass
    s, t = body.find("Описание"), body.find("Местоположение")
    if s != -1 and t > s:
        dom = body[s + len("Описание"):t].strip()
        if len(dom) > len(rec["description"]):
            rec["description"] = dom
    rec["location"] = (item.get("location") or {}).get("name")
    rec["address"] = item.get("address")
    rec["published_at_raw"], rec["published_at_iso"], _ = parse_date(item.get("sortFormatedDate"),
                                                                     item.get("finishTime"), fetched_at)
    seller = item.get("seller") or bi.get("seller") or {}
    rec["seller_name"] = seller.get("name")
    rec["seller_is_company"] = seller.get("isCompany")
    r = bi.get("rating") or {}
    rec["seller_rating"] = r.get("scoreFloat")
    rec["seller_reviews"] = r.get("activeReviewsCount")
    rec["params"] = {p.get("title"): p.get("description")
                     for p in (bi.get("paramsBlock") or {}).get("items", []) if p.get("title")}
    flags = {k: bool(item.get(k)) for k in ("isActive", "isClosed", "isArchived", "isDeleted", "isBlocked")}
    if flags["isBlocked"]:
        rec["listing_status"] = "blocked"
    elif flags["isDeleted"]:
        rec["listing_status"] = "deleted"
    elif flags["isArchived"]:
        rec["listing_status"] = "archived"
    elif flags["isClosed"]:
        rec["listing_status"] = "closed"
    elif flags["isActive"]:
        rec["listing_status"] = "active"
    else:
        rec["listing_status"] = "unknown"
    rec["fetch_status"] = "ok"
    return rec
