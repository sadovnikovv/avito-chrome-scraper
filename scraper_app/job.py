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
import traceback
import zipfile
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from . import browser_bridge, chrome_driver
from .paths import runs_dir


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
        self.error = None
        self.thread = None
        self.ch = None
        self.base_url = ""

    # ------------------------------------------------------------ управление
    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()

    def active(self):
        return self.thread is not None and self.thread.is_alive()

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
            "id": self.id, "active": self.active(), "phase": self.phase, "message": self.message,
            "list_done": self.list_done, "cards_done": self.cards_done, "cards_total": self.cards_total,
            "files": {k: f"/api/jobs/{self.id}/download/{k}" for k in self.files},
            "error": self.error,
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
            self.message = f"Остановлено. Сохранено: {len(self.list_total)} объявлений, {self.cards_done} карточек"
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
                try:
                    from . import browser_bridge
                    target = browser_bridge.arrange_tabs(ch, target) or target
                except Exception:
                    pass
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
        """Открыть страницу выдачи и вернуть управление: через 2 с, как только появились карточки
        или если загрузка повисла (Авито долго догружает рекламу)."""
        import threading
        d = self.ch.driver

        def nav():
            try:
                d.get(url)
            except Exception:
                try:
                    d.execute_script("window.stop();")
                except Exception:
                    pass

        th = threading.Thread(target=nav, daemon=True)
        th.start()
        for _ in range(100):  # до 20 с
            if self._stopping():
                raise chrome_driver.StoppedError()
            if not th.is_alive():
                break
            time.sleep(0.3)
            if _ >= 7 and self.ch._cards_present():
                break
        if th.is_alive():
            try:
                d.execute_script("window.stop();")
            except Exception:
                pass

    def collect_list(self):
        ch = self.ch
        d = ch.driver
        self.log("Ищу вкладку с поиском Авито в Chrome программы")
        first = self._wait_search_tab()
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
            self._goto_page(first if p == 1 else chrome_driver.with_page(self.base_url, p))
            chrome_driver.human_sleep(1, 2, self._stopping)
            if ch.is_blocked():
                if not ch.wait_challenge_passed(self._stopping):
                    raise chrome_driver.BlockedError("Авито ограничил доступ на странице выдачи")
            ch.scroll(self._stopping)
            items = chrome_driver.parse_listing_cards(d)
            new = [x for x in items if x["avito_id"] not in seen]
            for x in new:
                seen.add(x["avito_id"])
            self.list_total.extend(new)
            self.list_done = p
            self._save("list.json", self.list_total)
            nxt = chrome_driver.has_next_page(d)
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
                if i % 10 == 0 or i == len(todo):
                    self.log(f"  {i}/{len(todo)} [{rec.get('fetch_status')}] "
                             f"{(rec.get('title') or rec.get('list_title') or '')[:60]}")
                chrome_driver.human_sleep(0.8, 2.2, self._stopping)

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

def export_profile(dest_zip: str) -> str:
    from .paths import app_root
    src = app_root() / "chrome_profile"
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for f in src.rglob("*"):
            if f.is_file():
                try:
                    z.write(f, f.relative_to(src))
                except OSError:  # открытые Chrome файлы Windows не даёт прочитать
                    pass
    return dest_zip


def import_profile(src_zip: str):
    from .paths import app_root
    dst = app_root() / "chrome_profile"
    dst.mkdir(parents=True, exist_ok=True)
    for item in dst.iterdir():
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)
    with zipfile.ZipFile(src_zip) as z:
        z.extractall(dst)
