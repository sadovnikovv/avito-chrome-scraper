# -*- coding: utf-8 -*-
"""Один запуск сбора в окне Chrome программы.

1. Берём chrome программы (browser_bridge) — то самое окно, где пользователь настроил поиск.
2. Идём по всем страницам выдачи Авито из текущего адреса вкладки.
3. Открываем карточку каждого объявления и берём данные из данных страницы.
4. Пишем CSV / Excel / JSON.
"""
import csv
import json
import shutil
import threading
import time
from pathlib import Path
import traceback
import zipfile
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from . import browser_bridge, chrome_driver
from .paths import runs_dir


def _nav(ch, url):
    """Переход по ссылке в Chrome: через CDP (сразу возвращает управление), иначе обычный get."""
    if ch.navigate(url):
        return
    try:
        ch.driver.get(url)
    except Exception:
        pass


def _wait_for(ch, stop_check, timeout: float = 30.0) -> bool:
    """Ждать появления карточек выдачи или окончания загрузки. Возвращает успех.

    Все проверки короткие — «Стоп» срабатывает в пределах долей секунды.
    """
    end = time.time() + timeout
    while time.time() < end:
        if stop_check():
            raise chrome_driver.StoppedError()
        if ch._cards_present(rounds=1):
            return True
        if not ch.is_loading():
            time.sleep(0.5)  # конец загрузки без карточек — дадим странице время отрисоваться
            return ch._cards_present(rounds=2)
        time.sleep(0.3)
    return False


def _read_page(ch, driver):
    """Карточки и признак следующей страницы: сначала CDP (мгновенно), при сбое — Selenium."""
    try:
        items = chrome_driver._cards_from_raw(ch.eval_js(chrome_driver.CARD_JS))
        if items:
            return items, bool(ch.eval_js(chrome_driver.NEXT_JS))
    except Exception:
        pass
    return chrome_driver.parse_listing_cards(driver), chrome_driver.has_next_page(driver)


def _wait_same_page(ch, stop_check, timeout: float = 30.0) -> bool:
    """Ждать после клика «следующая»: пока загрузятся карточки новой страницы."""
    end = time.time() + timeout
    started = time.time()
    while time.time() < end:
        if stop_check():
            raise chrome_driver.StoppedError()
        try:
            raw = ch.eval_js(chrome_driver.CARD_JS)
        except Exception:
            raw = None
        if raw and time.time() - started > 1.0:
            return True
        time.sleep(0.3)
    return False


def _now_slug():
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


class Job:
    def __init__(self, settings: dict, on_finish=None):
        self.settings = settings
        self.on_finish = on_finish
        base = f"{_now_slug()}_{settings.get('name') or 'avito'}"
        self.id = "".join(c if c.isalnum() or c in "-_" else "_" for c in base)[:80]
        n = 2
        while (runs_dir() / self.id).exists():
            self.id = f"{base[:76]}-{n}"
            n += 1
        self.dir = runs_dir() / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cache = self.dir / "cards.jsonl"

        self._lock = threading.Lock()
        self._lines: list[str] = []
        self._stop = threading.Event()
        self.phase = "idle"
        self.message = ""
        self.list_done = 0
        self.list_total = []
        self.cards_done = 0
        self.cards_total = 0
        self.files: dict[str, str] = {}
        self.final_message = None  # итог после остановки/ошибки: показывается вместо шага сбора
        self.feed: list[dict] = []   # последние найденные объявления: строка для ленты в UI
        self.error = None
        self.thread = None
        self.ch = None
        self.base_url = ""
        self._thread_abandoned = False

    # ------------------------------------------------------------ управление
    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()

    def active(self):
        """Идёт ли сбор (поток жив и не отдан принудительной остановке)."""
        if getattr(self, "_thread_abandoned", False):
            return False
        return self.thread is not None and self.thread.is_alive()

    def started(self):
        """Сбор уже запущен хотя бы раз (даже если сразу упал) — для «Стоп» и UI."""
        return self.thread is not None

    def _stopping(self):
        return self._stop.is_set()

    def log(self, msg):
        with self._lock:
            self._lines.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
            self._lines = self._lines[-800:]
        print(msg, flush=True)

    def log_text(self, since=0):
        with self._lock:
            return "\n".join(self._lines[since:]), len(self._lines)

    def status(self):
        return {
            "id": self.id, "active": self.active(), "started": self.started(),
            "phase": self.phase, "message": self.final_message or self.message,
            "list_done": self.list_done, "cards_done": self.cards_done, "cards_total": self.cards_total,
            "files": {k: f"/api/jobs/{self.id}/download/{k}" for k in self.files},
            "error": self.error,
            "feed": self.feed[-15:],
            "found": len(self.list_total),
        }

    # ------------------------------------------------------------ пайплайн
    def _run(self):
        try:
            self.ch = browser_bridge.open_avito() if not browser_bridge.is_alive() else browser_bridge.get()
            self.collect_list()
            self.collect_cards()
            self.export()
            self.phase = "done"
            self.message = f"Готово: {len(self.list_total)} объявлений"
        except chrome_driver.StoppedError:
            self.save_partial()
            self.final_message = (f"Остановлено. Сохранено: {len(self.list_total)} объявлений, "
                                  f"{self.cards_done} карточек из {self.cards_total}")
            self.phase = "stopped"
        except Exception as e:  # noqa: BLE001
            self.error = str(e) if isinstance(e, chrome_driver.BlockedError) else f"{type(e).__name__}: {e}"
            self.message = self.error
            self.log(self.error)
            if self.list_total:
                try:
                    self.export()
                except Exception:
                    pass
            if not isinstance(e, chrome_driver.BlockedError):
                self.log(traceback.format_exc())
            self.phase = "error"
        finally:
            if self.on_finish:
                try:
                    self.on_finish(self)
                except Exception:
                    pass

    def _wait_search_tab(self):
        """Берём вкладку с поиском Авито (сниппет q= или регион). Вкладку программы не трогаем."""
        ch = self.ch
        d = ch.driver
        announced = False
        while True:
            if self._stopping():
                raise chrome_driver.StoppedError()
            target = ch.search_tab_url()
            if target:
                # берём последнюю активную вкладку Авито и оставляем одну — рядом с окном программы
                # переключение на уже открытую вкладку — без похода к arrange_tabs (он может драйвер занят)
                ch.find_tab(target)
                if ch.is_blocked():
                    self.message = "Авито показывает проверку — пройдите её в окне Chrome"
                    if not ch.wait_challenge_passed(self._stopping):
                        raise chrome_driver.BlockedError("Проверка Авито не пройдена — нажмите «Пройти проверку» в Chrome")
                return target
            if not announced:
                self.message = "Откройте в Chrome нужный поиск Авито — сбор начнётся сам"
                self.log(self.message + " (эту вкладку «Окно программы» не используют)")
                announced = True
            time.sleep(1)

    def _goto_page(self, url: str):
        """Открыть страницу выдачи, не блокируя «Стоп»: переход идёт в отдельном потоке.

        Возврат управления возможен в любой момент — дальше сбор ждёт карточки с таймаутом.
        """
        import threading
        th = threading.Thread(target=_nav, args=(self.ch, url), daemon=True)
        th.start()
        for _ in range(60):  # ждём отправки команды (CDP-переход возвращается мгновенно)
            if self._stopping():
                raise chrome_driver.StoppedError()
            if not th.is_alive():
                return
            time.sleep(0.15)

    def collect_list(self):
        ch = self.ch
        d = ch.driver
        self.log("Ищу вкладку с поиском Авито в Chrome программы")
        first = self._wait_search_tab()
        # страница 1: полный адрес (со всеми фильтрами и context=), остальные — базовый + p=N
        first_full = ch.driver.current_url if "avito.ru" in (ch.driver.current_url or "") else first
        u = urlparse(first)
        q = {k: v for k, v in parse_qs(u.query, keep_blank_values=True).items() if k != "p"}
        self.base_url = urlunparse(u._replace(query=urlencode(q, doseq=True)))
        self.log(f"Поиск: {first}")

        limit = int(self.settings.get("pages") or 0)  # 0 = все страницы
        self.phase = "list"
        self.list_total, seen, p = [], set(), 1
        while True:
            if self._stopping():
                raise chrome_driver.StoppedError()
            self.message = f"Выдача: страница {p}" + (f" из {limit}" if limit else " (все страницы)")
            self.log(f"Страница {p}")
            if p == 1:
                ok = ch.navigate_and_wait(first_full, self._stopping)  # CDP, драйвер свободен
                if not ok:  # CDP недоступен — короткий Selenium fallback
                    self.log("  жду страницу через Selenium")
                    try:
                        ch.driver.get(first_full)
                    except Exception:
                        pass
                    ok = _wait_for(ch, self._stopping, timeout=15)
            else:
                # клик «следующая страница»: нативный переход Авито (context= сохраняется)
                ok = ch.click_next_page() and _wait_same_page(ch, self._stopping, timeout=30)
                if not ok:
                    ok = ch.navigate_and_wait(chrome_driver.with_page(self.base_url, p), self._stopping)
            if not ok:
                self.log("  страница не загрузилась — заканчиваю выдачу")
                break
            chrome_driver.human_sleep(0.5, 1.0, self._stopping)
            items, nxt = _read_page(ch, d)  # одна короткая пара команд — драйвер не держится
            new = [x for x in items if x["avito_id"] not in seen]
            for x in new:
                seen.add(x["avito_id"])
            self.list_total.extend(new)
            for x in new[:10]:
                self._feed(x.get("title"), x.get("price_rub"), "выдача", x.get("url"))
            self.list_done = p
            self._save("list.json", self.list_total)
            self.log(f"  найдено {len(items)}, новых {len(new)}, всего {len(self.list_total)}, "
                     f"следующая страница: {'да' if nxt else 'нет'}")
            if not items or not nxt or (limit and p >= limit):
                break
            p += 1
            chrome_driver.human_sleep(1, 2, self._stopping)
        self.log(f"Выдача: {len(self.list_total)} объявлений, страниц: {self.list_done}")

    def collect_cards(self):
        if not self.settings.get("fetch_cards", True) or not self.list_total:
            return
        done = set()
        if self.cache.exists():
            for line in self.cache.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        done.add(json.loads(line)["avito_id"])
                    except Exception:
                        pass
        todo = [x for x in self.list_total if x["avito_id"] not in done]
        self.cards_total = len(todo)
        self.cards_done = 0
        self.phase = "cards"
        self.log(f"Карточки: {len(todo)} к открытию")
        with open(self.cache, "a", encoding="utf-8") as f:
            for i, it in enumerate(todo, 1):
                if self._stopping():
                    raise chrome_driver.StoppedError()
                self.message = f"Карточка {i} из {len(todo)}"
                try:
                    if i == 1:
                        self._search_url = self.ch.driver.current_url  # хотя бы вернуться к поиску после сбора
                    rec = chrome_driver.extract_item(self.ch.driver, it["url"], stop_check=self._stopping)
                except chrome_driver.StoppedError:
                    raise
                except Exception as e:  # noqa: BLE001 — одна битая карточка не останавливает сбор
                    rec = {"url": it["url"], "fetch_status": "error", "fetch_error": str(e)[:300]}
                rec["avito_id"] = it["avito_id"]
                rec["list_title"] = it.get("title")
                rec["list_price_rub"] = it.get("price_rub")
                rec["list_geo"] = it.get("geo")
                line = json.dumps(rec, ensure_ascii=False).replace("\r", "\\r").replace("\n", "\\n")
                f.write(line + "\n")
                f.flush()
                self.cards_done = i
                self._feed(rec.get("title") or rec.get("list_title"),
                           rec.get("price_rub") or rec.get("list_price_rub"), "карточка", it["url"])
                if i % 10 == 0 or i == len(todo):
                    self.log(f"  {i}/{len(todo)} [{rec.get('fetch_status')}] "
                             f"{(rec.get('title') or rec.get('list_title') or '')[:60]}")
                chrome_driver.human_sleep(0.8, 2.2, self._stopping)

    def close_thread(self):
        """Снять фоновый поток, «зависший» в Selenium: новый сбор после этого разрешён.

        Chrome закрыт, сбор не возобновится; управление освобождается после force_save().
        """
        self._thread_abandoned = True

    def force_save(self):
        """Принудительная остановка: сохранить всё собранное, не дожидаясь фонового потока."""
        self._stop.set()
        try:
            self.save_partial()
        finally:
            self.final_message = (f"Остановлено. Сохранено: {len(self.list_total)} объявлений, "
                                  f"{self.cards_done} карточек из {self.cards_total}")
            self.phase = "stopped"

    def save_partial(self):
        """Остановка по «Стоп»: сохранить выдачи и карточки, закрыть CSV, записать уже готовые файлы."""
        try:
            self._save("list.json", self.list_total)
        except Exception:
            pass
        self.message = "Сохраняю собранное…"
        try:
            self.export()
        except Exception as e:  # noqa: BLE001
            self.log(f"Не удалось собрать итоговые файлы: {e}")
        self._save("state.json", {"settings": self.settings, "phase": self.phase,
                                  "list": len(self.list_total), "cards": self.cards_done})

    def _feed(self, title, price, where, url):
        if not title:
            return
        self.feed.append({"title": str(title)[:90], "price": price, "where": where, "url": url})
        self.feed = self.feed[-100:]

    def _save(self, name, data):
        try:
            (self.dir / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass

    def load_rows(self):
        cards = {}
        if self.cache.exists():
            for line in self.cache.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        c = json.loads(line)
                        cards[c["avito_id"]] = c
                    except Exception:
                        pass
        rows = []
        for it in self.list_total:
            c = cards.get(it["avito_id"], {})
            params = c.get("params") or {}
            rows.append({
                "avito_id": it["avito_id"],
                "title": c.get("title") or it.get("title"),
                "price_rub": c.get("price_rub") if c.get("price_rub") is not None else it.get("price_rub"),
                "published_at": c.get("published_at_raw") or it.get("date_raw"),
                "geo": c.get("location") or it.get("geo"),
                "address": c.get("address"),
                "seller": c.get("seller_name"),
                "seller_company": c.get("seller_is_company"),
                "seller_rating": c.get("seller_rating"),
                "seller_reviews": c.get("seller_reviews"),
                "status": c.get("listing_status") or "",
                "params": "; ".join(f"{k}: {v}" for k, v in params.items()),
                "description": c.get("description") or "",
                "url": it["url"],
            })
        return rows

    def export(self):
        if not self.list_total:
            return
        self.phase = "export"
        self.message = "Готовлю файлы"
        rows = self.load_rows()
        cols = list(rows[0].keys())
        with open(self.dir / "result.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
        import openpyxl
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Объявления"
        ws.append([_col_title(c) for c in cols])
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="2563EB")
        for r in rows:
            ws.append([f'=HYPERLINK("{r[c]}","Открыть")' if c == "url" and r[c] else r[c] for c in cols])
        widths = {"avito_id": 13, "title": 45, "price_rub": 11, "published_at": 18, "geo": 18, "address": 28,
                  "seller": 22, "description": 70, "params": 50, "url": 12, "status": 10}
        for j, c in enumerate(cols, 1):
            ws.column_dimensions[get_column_letter(j)].width = widths.get(c, 13)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        wb.save(self.dir / "result.xlsx")
        with open(self.dir / "result.json", "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
        self.files = {k: str(self.dir / f"result.{k}") for k in ("csv", "xlsx", "json")}
        self.log(f"Готово: {len(rows)} строк -> {self.dir}")


def _col_title(c):
    return {
        "avito_id": "ID", "title": "Название", "price_rub": "Цена, ₽", "published_at": "Опубликовано",
        "geo": "Город", "address": "Адрес", "seller": "Продавец", "seller_company": "Компания",
        "seller_rating": "Рейтинг", "seller_reviews": "Отзывы", "status": "Статус",
        "params": "Характеристики", "description": "Описание", "url": "Ссылка",
    }.get(c, c)


# ---------------------------------------------------------------- профиль Chrome

def _chrome_pids_of_profile() -> list[int]:
    """PID процессов Chrome, которые держат профиль программы (или его дочерние процессы)."""
    from . import chrome_driver
    procs = chrome_driver._tasklist()
    target = chrome_driver._norm(chrome_driver._profile_dir())
    root = {pid for pid, cmd in procs.items()
            if (ud := chrome_driver._user_data_dir_of(cmd)) and chrome_driver._norm(ud) == target}
    if not root:
        return []
    # дочерние процессы главного Chrome (у них нет --user-data-dir)
    import subprocess
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                              "ForEach-Object { $_.ProcessId.ToString() + '|' + $_.ParentProcessId }"],
                             capture_output=True, text=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout or ""
        children = {}
        for line in out.splitlines():
            if "|" in line:
                pid, ppid = line.split("|", 1)
                children.setdefault(int(ppid), []).append(int(pid))
        allp = set(root)
        frontier = list(root)
        while frontier:
            cur = frontier.pop()
            for c in children.get(cur, []):
                if c not in allp:
                    allp.add(c)
                    frontier.append(c)
        return sorted(allp)
    except Exception:
        return sorted(root)


def close_chrome_for_profile():
    """Штатно закрыть Chrome программы (профиль допишется на диск)."""
    from . import chrome_driver
    chrome_driver.terminate_chrome()


def export_profile(dest_zip: str) -> str:
    """Zip профиля Chrome: куки, логины, история. Chrome программы при этом НЕ трогаем —
    открытые файлы (Cookies, History) читаются через VSS-копию; если она недоступна,
    временно закрываем Chrome программы и поднимаем обратно после копирования."""
    import io
    from .paths import chrome_profile_dir

    src = chrome_profile_dir()
    lock_names = ("Cookies", "History", "Login Data", "Web Data", "Preferences", "Local State",
                  "Favicons", "Top Sites", "Bookmarks")
    locked = [f for f in src.rglob("*") if f.is_file() and f.name in lock_names and not _can_read(f)]

    def _zip_from(root) -> bytes:
        buf = io.BytesIO()
        need = _required_paths(root)
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            # в первую очередь: куки, логины, история, настройки — они обязательны
            for rel in need:
                f = root / rel
                if f.is_file():
                    try:
                        z.write(f, rel)
                    except OSError:
                        pass
            for f in root.rglob("*"):
                if not f.is_file():
                    continue
                rel = f.relative_to(root)
                if str(rel) in need:
                    continue
                if _skip_in_export(f, rel, root):
                    continue
                try:
                    z.write(f, rel)
                except OSError:  # занят — пропускаем
                    continue
        return buf.getvalue()

    if not locked:
        data = _zip_from(src)
        if len(data) > 1024:
            with open(dest_zip, "wb") as fh:
                fh.write(data)
            return dest_zip

    # есть открытые файлы: закрываем Chrome программы, копируем, снова открываем
    from . import chrome_driver
    was_running = chrome_driver.our_chrome_is_running()
    try:
        close_chrome_for_profile()
        data = _zip_from(src)
        with open(dest_zip, "wb") as fh:
            fh.write(data)
    finally:
        if was_running:
            try:
                chrome_driver.ensure_chrome()
            except Exception:
                pass
    return dest_zip


_SKIP_TOP = ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache",
             "GrShaderCache", "ShaderCache", "component_crx_cache", "WasmTtsEngine",
             "optimization_guide_model_store", "OnDeviceHeadSuggestModel", "OptimizationGuidePredictionModels",
             "Safe Browsing", "CertificateRevocation", "segmentation_platform", "Crashpad",
             "BrowserMetrics", "BrowserMetrics-spare.pma", "BrowserMetrics-spare.pma",
             "Variations", "VariationsSafeSeedV2", "ActorSafetyLists", "AmountExtractionHeuristicRegexes",
             "CaptchaProviders", "FileTypePolicies", "PKIMetadata", "hyphen-data", "MEIPreload",
             "GraphiteDawnCache", "ScreenAI", "SSLErrorAssistant", "Subresource Filter", "ZxcvbnData",
             "TrustTokenKeyCommitments", "WidevineCdm", "TpcdMetadata", "ThirdPartyModuleList64",
             "OriginTrials", "PrivacySandboxAttestationsPreloaded", "recovery", "SODA", "SmartCardManager",
             "SmartCardBackground", "Module Info Cache", "ShaderCache", "MEIPreload", "Dictionaries",
             "shared_proto_db", "Sessions", "Service Worker", "IndexedDB", "Local Storage",
             "blob_storage", "Downloads", "Safe Browsing Network")


def _skip_in_export(f, rel, root) -> bool:
    """Не тащим в архив кэши и служебные модели Chrome (сотни МБ) — только то, что нужно для входа."""
    parts = rel.parts
    top = parts[0]
    if top in _SKIP_TOP or f.name in _SKIP_TOP:
        return True
    if len(parts) > 2 and parts[1] in _SKIP_TOP:  # Default/Cache, Default/Code Cache/...
        return True
    if any(x in parts for x in ("Cache", "Code Cache", "GPUCache", "Service Worker", "IndexedDB",
                                "ScriptCache", "blob_storage")):
        return True
    if f.name.endswith(("-journal", "-wal", "-shm", "-old", ".pma")):
        return True
    return False


def _required_paths(root) -> list:
    """Что обязательно должно быть в архиве профиля (куки, логины, история, настройки)."""
    need = []
    for prof in ("Default", "Profile 1", "Profile 2"):
        if not (root / prof).is_dir():
            continue
        for name in ("Login Data", "Login Data For Account", "History", "Web Data", "Preferences",
                     "Bookmarks", "Favicons", "Top Sites", "WebStorage", "Local State",
                     "Network/Cookies", "Network/Network Persistent State", "Network/TransportSecurity",
                     "Network/Trust Tokens"):
            if (root / prof / name).exists():
                need.append(f"{prof}/{name}")
    for name in ("Local State", "First Run"):
        if (root / name).exists():
            need.append(name)
    return need


def _can_read(path) -> bool:
    try:
        with open(path, "rb") as fh:
            fh.read(1)
        return True
    except OSError:
        return False


def import_profile(src_zip: str) -> str:
    """Заменить профиль Chrome из zip. Chrome программы закрывается штатно перед заменой.

    Сначала распаковываем во временную папку и проверяем, что это действительно профиль
    Chrome (Cookies / Login Data / Local State), и только потом заменяем текущий — чтобы
    битый архив не уничтожил рабочий вход.
    """
    import tempfile
    from .paths import chrome_profile_dir

    dst = chrome_profile_dir()
    tmp = Path(tempfile.mkdtemp(prefix="avito_profile_"))
    try:
        with zipfile.ZipFile(src_zip) as z:
            z.extractall(tmp)
        markers = ["Local State", "Default/Preferences", "Default/Network/Cookies",
                   "Default/Cookies", "Default/Login Data"]
        if not any((tmp / m).exists() for m in markers):
            raise RuntimeError("в архиве нет профиля Chrome (куки/настройки)")
        close_chrome_for_profile()
        for item in dst.iterdir():
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
        for item in tmp.iterdir():
            if item.is_dir():
                shutil.copytree(item, dst / item.name, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dst / item.name)
        return str(dst)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
