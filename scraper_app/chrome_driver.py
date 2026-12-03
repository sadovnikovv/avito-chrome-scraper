# -*- coding: utf-8 -*-
"""Работа с системным Google Chrome через remote debugging (подход как в extract_perplexity_passive.py).

Chrome запускается с постоянным профилем программы и --remote-debugging-port=9222.
Если уже запущен Chrome программы на этом порту — переиспользуем его, не закрывая.
Пользователь работает в обычном Chrome, сессия Авито сохраняется между запусками.
"""
import os
from datetime import datetime, timedelta, timezone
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


def _start_chrome(reuse: bool = False) -> subprocess.Popen:
    args = [chrome_exe(),
            f"--remote-debugging-address={DEBUG_HOST}",
            f"--remote-debugging-port={DEBUG_PORT}"]
    if not reuse:
        args.append(f"--user-data-dir={_profile_dir()}")
    args += [*HUMAN_ARGS, START_URL]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)


def _another_chrome_is_running() -> bool:
    """Если Chrome открыт без нашего профиля, он «съест» запуск и профиль программы не загрузится."""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/NH"],
                             capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return "chrome.exe" in (out or "").lower()
    except Exception:
        return False


def wait_chrome(timeout: int = 40) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if debug_alive():
            return True
        time.sleep(0.3)
    return False


def ensure_chrome(open_start: bool = True) -> subprocess.Popen | None:
    """Запустить Chrome программы, если он ещё не работает. Существующее окно не трогаем."""
    if debug_alive():
        return None
    # Если уже открыт обычный Chrome, запуск нового процесса вернёт управление в старое окно
    # и профиль программы не загрузится (cookie/логины не подтянутся). Управляем старым окном:
    # открываем новое окно с постоянным профилем программы и закрываем лишнее.
    reuse = _another_chrome_is_running()
    proc = _start_chrome(reuse=reuse)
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
        self.driver.set_page_load_timeout(20)  # Авито грузит рекламу долго; нужное обычно готово раньше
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
        """URL вкладки с поиском Авито (есть q= или /moskva?...) — никогда не вкладка программы."""
        for u in self.urls:
            if "avito.ru" in u and "127.0.0.1" not in u and ("q=" in u or "?" in u):
                return u
        return None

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

    def tabs(self) -> list[dict]:
        """Вкладки окна в порядке слева направо (Selenium window_handles сохраняет порядок табов)."""
        import requests
        try:
            targets = {t.get("id"): t.get("url") or "" for t in
                       requests.get(f"{self._cdp_port}/json/list", timeout=3).json() if t.get("type") == "page"}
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
        """Переключиться на вкладку с этим адресом (по началу адреса)."""
        try:
            for h in self.driver.window_handles:
                self.driver.switch_to.window(h)
                if (self.driver.current_url or "").startswith(url):
                    return True
        except Exception:
            pass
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
        """Сделать вкладку программы самой левой.

        CDP не умеет переставлять табы. Приём: запомнить адреса вкладок, закрыть все,
        открыть по порядку [Окно программы] | [Авито] — так вкладка программы всегда первая.
        """
        import requests
        tabs = self.tabs()
        ui = next((t for t in tabs if "127.0.0.1" in t["url"]), None)
        if not ui:
            return False
        if ui["order"] == 0 and (len(tabs) < 2 or tabs[1]["order"] == 1 and "avito.ru" in tabs[1]["url"]):
            return True
        keep = [ui["url"]] + [t["url"] for t in tabs if t["id"] != ui["id"] and "avito.ru" in t["url"]]
        if len(tabs) > len(keep):  # есть посторонние вкладки — их не трогаем
            return False
        # закрываемся правильно: активной должна стать вкладка, которую НЕ закрываем
        try:
            self.driver.switch_to.window(ui["id"])
        except Exception:
            return False
        for t in tabs:
            if t["id"] == ui["id"]:
                continue
            try:
                requests.get(f"{self._cdp_port}/json/close/{t['id']}", timeout=3)
            except Exception:
                pass
            time.sleep(0.2)
        # теперь единственная вкладка — программа; Авито открываем справа
        for url in keep[1:]:
            self.driver.switch_to.window(self.driver.window_handles[0])
            self.new_tab(url)
        try:
            self.driver.switch_to.window(ui["id"])
        except Exception:
            pass
        return True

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
        """Вкладку программы — на первое место слева и в фокус."""
        import requests
        ui = next((t for t in self.tabs() if "127.0.0.1" in t["url"]), None)
        if not ui:
            return
        requests.get(f"{self._cdp_port}/json/activate/{ui['id']}", timeout=3)
        try:
            self.driver.switch_to.window(ui["id"])
        except Exception:
            pass
        if ui["order"] != 0:
            self._move_tab_after_ui(ui["id"])

    def _move_tab_after_ui(self, tab_id):
        """Переставить вкладку сразу после вкладки программы (если она не там).

        Chrome не даёт переместить таб по CDP; используем приём «пересоздание»:
        вкладка откр��вается заново справа от программы — так порядок всегда
        [Окно программы] | [поиск Авито].
        """
        try:
            tabs = self.tabs()
            ui = next((t for t in tabs if "127.0.0.1" in t["url"]), None)
            target = next((t for t in tabs if t["id"] == tab_id), None)
            if not ui or not target or target["order"] == ui["order"] + 1:
                return
            url = target["url"]
            requests_ = __import__("requests")
            requests_.get(f"{self._cdp_port}/json/close/{tab_id}", timeout=3) if not target["active"] else None
            self._activate_leftmost_ui()  # программа — первая
            self.new_tab(url)             # новая вкладка — в крайнюю правую позицию
        except Exception:
            pass

    def _close_tab(self, tab_id):
        import requests
        if tab_id == self.driver.current_window_handle:
            return  # нельзя закрыть активную до переключения
        try:
            requests.get(f"{self._cdp_port}/json/close/{tab_id}", timeout=3)
        except Exception:
            pass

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

    def _cards_present(self) -> bool:
        try:
            return bool(self.driver.find_elements(By.CSS_SELECTOR, '[data-marker="item"]'))
        except Exception:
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


def parse_listing_cards(driver) -> list:
    """Карточки выдачи -> [{avito_id, title, price_raw, price_rub, url, geo, date_raw}]."""
    import re
    out, seen = [], set()
    for card in driver.find_elements(By.CSS_SELECTOR, '[data-marker="item"]'):
        try:
            el = card.find_element(By.CSS_SELECTOR, '[data-marker="item-title"]')
        except Exception:
            continue
        a = el
        if el.tag_name != "a":
            try:
                a = el.find_element(By.CSS_SELECTOR, "a[href]")
            except Exception:
                continue
        href = (a.get_attribute("href") or "").split("?")[0]
        m = re.search(r"_(\d{5,})/?$", href)
        if not href or not m or m.group(1) in seen:
            continue
        aid = m.group(1)
        seen.add(aid)
        title = (a.get_attribute("title") or a.text or "").strip()
        price_txt = ""
        for sel in ('[itemprop="price"]', '[data-marker="item-price"]'):
            try:
                pe = card.find_element(By.CSS_SELECTOR, sel)
                price_txt = pe.get_attribute("content") or pe.text
                if price_txt:
                    break
            except Exception:
                continue
        geo = date_raw = None
        try:
            meta = card.find_element(By.CSS_SELECTOR, '[data-marker="item-specific-info"]')
            parts = [x.strip() for x in meta.text.split("\n") if x.strip()]
            if not parts:
                parts = [x.text.strip() for x in meta.find_elements(By.CSS_SELECTOR, "*") if x.text.strip()]
            if parts:
                geo = parts[0]
            if len(parts) > 1:
                date_raw = parts[-1]
        except Exception:
            pass
        digits = re.sub(r"\D", "", price_txt or "")
        out.append({"avito_id": aid, "title": title,
                    "price_raw": (price_txt or "").replace("\xa0", " ").strip(),
                    "price_rub": int(digits) if digits else None,
                    "url": href, "geo": geo, "date_raw": date_raw})
    return out


def has_next_page(driver) -> bool:
    try:
        el = driver.find_element(By.CSS_SELECTOR, '[data-marker="pagination-button/nextPage"]')
        cls = el.get_attribute("class") or ""
        return el.is_enabled() and "disabled" not in cls
    except Exception:
        try:
            el = driver.find_element(By.CSS_SELECTOR, 'a[aria-label="Следующая страница"]')
            return el.is_enabled()
        except Exception:
            return False


def with_page(url: str, page: int) -> str:
    from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
    u = urlparse(url)
    q = {k: v for k, v in parse_qs(u.query, keep_blank_values=True).items() if k != "p"}
    if page > 1:
        q["p"] = [str(page)]
    return urlunparse(u._replace(query=urlencode(q, doseq=True)))


MSK = timezone(timedelta(hours=3))
MONTHS = {m: i for i, m in enumerate(
    ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
     "августа", "сентября", "октября", "ноября", "декабря"], 1)}




def extract_item(driver, url: str, stop_check=None) -> dict:
    """Карточка объявления из данных страницы Авито (window.__staticRouterHydrationData)."""
    from ._helpers import html_to_text, parse_date, MSK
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

    th = threading.Thread(target=nav, daemon=True)
    th.start()
    t0 = time.time()
    while not done["v"] and time.time() - t0 < 20:  # не ждём бесконечно рекламу
        if stop_check and stop_check():
            raise StoppedError("остановлено пользователем")
        time.sleep(0.3)
    if not done["v"]:
        try:
            driver.execute_script("window.stop();")
        except Exception:
            pass
    human_sleep(0.8, 1.6, stop_check)
    try:
        driver.execute_script("window.scrollBy(0, 700);")
    except Exception:
        pass
    data = driver.execute_script("return window.__staticRouterHydrationData || null")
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
