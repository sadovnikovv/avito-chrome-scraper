# -*- coding: utf-8 -*-
"""Локальный веб-сервер: UI + API. Слушает только 127.0.0.1, доступ по токену из адреса."""
import json
import os
import secrets
import time
import zipfile
import socket
import threading
import webbrowser

from flask import Flask, jsonify, request, send_from_directory, abort

from . import browser_bridge
from . import job as jobs
from . import paths

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 ** 3  # профиль бывает большой

def _token_file():
    try:
        from .paths import app_root
        return app_root() / "token.txt"
    except Exception:
        return None


def _load_or_make_token() -> str:
    """Постоянный токен в папке данных: адрес <?token=...> работает и после перезапуска программы.

    AVITO_SERVER_TOKEN принудительно НЕ используется: иначе одноразовый токен из старого
    процесса оставлял «мертвые» адреса и приводил к дублям вкладок программы.
    """
    f = _token_file()
    try:
        if f and f.exists() and f.read_text(encoding="utf-8").strip():
            return f.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    tok = secrets.token_urlsafe(16)
    try:
        if f:
            f.write_text(tok, encoding="utf-8")
    except Exception:
        pass
    return tok


def _ui_error_report():
    """Приём ошибок JS из интерфейса (sendBeacon) — для наблюдения, без изменений в работе."""
    try:
        from . import observer
        d = request.get_json(force=True, silent=True) or request.form.to_dict() or {}
        observer.add_ui_error(d if isinstance(d, dict) else {"message": str(d)})
    except Exception:
        pass
    return ("", 204)


app.add_url_rule("/api/ui-error", "ui_error_report", _ui_error_report, methods=["POST"])


TOKEN = _load_or_make_token()
_current: jobs.Job | None = None
_last_job: "jobs.Job | None" = None  # последний запущенный сбор: «Стоп» и лог работают и после ошибки
_lock = threading.Lock()


@app.before_request
def _gate():
    if request.path.startswith("/api/"):
        t = request.args.get("token") or request.headers.get("X-Token")
        if t != TOKEN:
            abort(403)


@app.get("/")
def index():
    if request.args.get("token") != TOKEN:
        abort(403, "Откройте приложение через ярлык")
    return send_from_directory(paths.ui_dir(), "index.html")


@app.get("/static/<path:name>")
def static_file(name):
    return send_from_directory(paths.ui_dir(), name)


# ------------------------------------------------------------------ статус
@app.get("/api/status")
def status():
    with _lock:
        cur = _current.status() if _current else None
    if cur is None:
        cur = _last_job_status()  # после перезапуска: показать прошлый запуск и его файлы
    return jsonify(current=cur)


def _last_job_status():
    """Краткий итог последнего запуска, чтобы блок прогресса не был пустым после перезапуска."""
    try:
        import json as _js
        dirs = sorted([d for d in paths.runs_dir().iterdir() if d.is_dir()], reverse=True)
        if not dirs:
            return None
        d = dirs[0]
        files = {k: f"/api/jobs/{d.name}/download/{k}" for k in ("csv", "xlsx", "json")
                 if (d / f"result.{k}").exists()}
        return {"id": d.name, "active": False, "phase": "done" if files else "stopped",
                "message": "Последний запуск (программа была перезапущена)", "list_done": 0,
                "cards_done": 0, "cards_total": 0, "files": files, "error": None}
    except Exception:
        return None


@app.get("/api/log")
def log():
    since = int(request.args.get("since", 0))
    with _lock:
        job = _current or _last_job
        if not job:
            return jsonify(text="", next=0)
        text, n = job.log_text(since)
    return jsonify(text=text, next=n)


@app.get("/api/issues")
def issues():
    from . import observer
    return jsonify(issues=observer.list_issues())


@app.get("/api/monitor")
def monitor():
    """Наблюдение за окном Chrome до запуска: для блока «Прогресс» и живой ленты."""
    try:
        from . import browser_bridge
        if not browser_bridge.is_alive():
            return jsonify(alive=False, state=None)
        ch = browser_bridge.get()
        tab = next((t for t in ch.tabs() if "avito.ru" in t["url"]), None)
        if not tab:
            return jsonify(alive=True, state=None, url="")
        st = ch.challenge_state()
        is_search = "q=" in tab["url"] or "?" in tab["url"]
        return jsonify(alive=True, url=tab["url"], challenge=bool(st.get("challenge")),
                       search=is_search)
    except Exception as e:  # noqa: BLE001
        return jsonify(alive=False, state=None, error=str(e))


# ------------------------------------------------------------------ сбор
@app.post("/api/start")
def start():
    global _current
    s = request.get_json(force=True) or {}
    with _lock:
        if _current and _current.active():
            return jsonify(error="Сбор уже идёт"), 409
        from . import observer
        observer.record("action", "Нажата кнопка «Начать сбор»", json.dumps(s, ensure_ascii=False))
        _current = jobs.Job(s, on_finish=_on_job_finish)
        _last_job = _current
        _current.start()
    return jsonify(ok=True, id=_current.id)


def _on_job_finish(job):
    # Вкладки пользователя НЕ закрываются и не пересоздаются. Только возвращаем фокус
    # на окно программы с сообщением об итоге (рабочая вкладка закрывается самим Job).
    try:
        import threading as _th

        def _focus_ui():
            try:
                from . import browser_bridge
                ch = browser_bridge.get()
                ch.find_tab(ui_url())
            except Exception:
                pass

        _th.Thread(target=_focus_ui, daemon=True).start()
    except Exception:
        pass


@app.post("/api/stop")
def stop():
    with _lock:
        job = _current or _last_job
    print("[STOP] получена команда остановки", flush=True)
    if job:
        job.stop()
        # если поток «завис» на ответе Chrome, через 20 с принудительно сохраняем и отпускаем управление
        def _force():
            print("[STOP] фоновый поток не завершился — принудительное сохранение через 6 с", flush=True)
            for _ in range(12):  # 6 с — если сбор не успел остановиться сам, сохраняем принудительно
                if not job.active():
                    return
                time.sleep(0.5)
            job.force_save()
            job.close_thread()
            # драйвер Chrome мог зависнуть на переходе: останавливаем загрузку и отключаемся
            try:
                from . import browser_bridge, chrome_driver
                ch = browser_bridge._driver
                if ch and ch.driver:
                    import threading as _th
                    _th.Thread(target=lambda: _unstick(ch), daemon=True).start()
            except Exception:
                pass
        import threading as _th
        _th.Thread(target=_force, daemon=True).start()
    return jsonify(ok=True)


# ------------------------------------------------------------------ окно Chrome программы
def _unstick(ch):
    """Снять зависшую загрузку страницы, чтобы Chrome перестал «держать» драйвер."""
    ch.stop_loading()


@app.post("/api/browser/open")
def browser_open():
    """Открыть Chrome программы. Если на машине уже открыт чужой Chrome — сначала предупреждаем,
    а с allow_close_other=true закрываем его (иначе Chrome перехватит запуск и вход/куки потеряются)."""
    s = request.get_json(force=True) or {}
    from . import chrome_driver
    try:
        if chrome_driver.debug_alive():
            threading.Thread(target=browser_bridge.open_avito, daemon=True).start()
            return jsonify(ok=True)
        if chrome_driver.other_chrome_running():
            if not s.get("allow_close_other"):
                return jsonify(ok=False, error="Chrome уже открыт с другим профилем — он перехватит запуск "
                                               "и вход/куки не загрузятся. Закройте окна Chrome вручную "
                                               "или включите галочку «Спрашивать, если Chrome открыт» и "
                                               "нажмите «Открыть браузер» ещё раз — программа закроет Chrome "
                                               "программы сама.")
            chrome_driver.terminate_chrome()
        chrome_driver.ensure_chrome()
        threading.Thread(target=browser_bridge.open_avito, daemon=True).start()
        return jsonify(ok=True)
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error=str(e)), 500


@app.get("/api/browser/challenge")
def browser_challenge():
    try:
        if not browser_bridge.is_alive():
            return jsonify(alive=False, challenge=False, url="")
        ch = browser_bridge.get()
        st = ch.challenge_state()
        st["alive"] = True
        return jsonify(st)
    except Exception:
        return jsonify(alive=False, challenge=False, url="")


@app.get("/api/browser/state")
def browser_state():
    # «браузер открыт» = окно программы живо ИЛИ идёт сбор в программе (даже пока Chrome стартует)
    alive = browser_bridge.is_alive() or bool(_current and _current.active())
    return jsonify(alive=alive)


def start_job(settings: dict) -> dict:
    global _current
    with _lock:
        if _current and _current.active():
            return {"error": "Сбор уже идёт"}
        _current = jobs.Job(settings, on_finish=lambda j: None)
        _current.start()
    return {"ok": True, "id": _current.id}


def serve_close():
    global _current
    with _lock:
        if _current:
            _current.stop()


@app.post("/api/browser/close")
def browser_close():
    return jsonify(ok=True)


# ------------------------------------------------------------------ прошлые запуски и файлы
@app.get("/api/jobs")
def list_jobs():
    out = []
    for d in sorted(paths.runs_dir().iterdir(), reverse=True):
        if d.is_dir():
            out.append({"id": d.name,
                        "rows": _count_lines(d / "cards.jsonl"),
                        "has_result": (d / "result.xlsx").exists()})
    return jsonify(jobs=out[:50])


def _count_lines(p):
    try:
        with open(p, encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


@app.get("/api/jobs/<job_id>/download/<kind>")
def download(job_id, kind):
    names = {"csv": "result.csv", "xlsx": "result.xlsx", "json": "result.json"}
    d = paths.runs_dir() / job_id
    if kind not in names or not (d / names[kind]).exists():
        abort(404)
    return send_from_directory(str(d), names[kind], as_attachment=True,
                               download_name=f"{job_id}.{kind}")


# ------------------------------------------------------------------ профиль
@app.get("/api/profile/info")
def profile_info():
    return jsonify(dir=str(paths.chrome_profile_dir()), portable=paths.portable_mode(),
                   program_dir=str(paths.program_dir()))


@app.post("/api/profile/portable")
def profile_portable():
    """Хранить профиль Chrome (куки, логины, история) рядом с программой или в LOCALAPPDATA."""
    enable = bool((request.get_json(force=True) or {}).get("enable"))
    d = paths.set_portable(enable)
    return jsonify(ok=True, portable=paths.portable_mode(), program_dir=str(d),
                   note="Изменение применится после перезапуска программы")


@app.post("/api/profile/export")
def profile_export():
    dest = paths.app_root() / "profile_export.zip"
    try:
        jobs.export_profile(str(dest))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Не удалось сохранить профиль: {e}"), 500
    import io
    data = dest.read_bytes()
    if len(data) < 1024:
        dest.unlink(missing_ok=True)
        return jsonify(error="Профиль пуст или недоступен для чтения. Закройте Chrome и повторите."), 500
    dest.unlink(missing_ok=True)
    from flask import send_file
    return send_file(io.BytesIO(data), as_attachment=True, download_name="avito_profile.zip",
                     mimetype="application/zip")


@app.post("/api/profile/import")
def profile_import():
    f = request.files.get("file")
    if not f:
        return jsonify(error="Файл не выбран"), 400
    tmp = paths.app_root() / "profile_import.zip"
    f.save(tmp)
    try:
        if not zipfile.is_zipfile(tmp):
            return jsonify(error="Файл не похож на экспортированный профиль (.zip)"), 400
        with _lock:
            if _current and _current.active():
                return jsonify(error="Идёт сбор — сначала остановите его"), 409
            jobs.import_profile(str(tmp))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Импорт не удался: {e}"), 500
    finally:
        tmp.unlink(missing_ok=True)
    return jsonify(ok=True)


@app.post("/api/shutdown")
def shutdown():
    with _lock:
        if _current:
            _current.stop()
    def _exit():
        # сначала штатно закрываем Chrome программы, чтобы он записал профиль (cookies, вход, история)
        try:
            from . import chrome_driver
            chrome_driver.close_program_chrome()
        except Exception:
            pass
        os._exit(0)
    threading.Timer(0.3, _exit).start()
    return jsonify(ok=True)


def pick_port():
    # AVITO_PORT пойдёт через обычный поиск: занятый порт (висящий старый сервер) просто пропускаем
    if os.environ.get("AVITO_PORT"):
        p = int(os.environ["AVITO_PORT"])
        for q in range(p, p + 20):
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", q))
                    return q
                except OSError:
                    continue
    for p in range(8765, 8790):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_PORT = None


def ui_url() -> str:
    if not _PORT:
        raise RuntimeError("сервер ещё не запущен (пустое ui_url)")
    return f"http://127.0.0.1:{_PORT}/?token={TOKEN}"


from werkzeug.serving import make_server


def serve(open_browser=True, port: int | None = None):
    """Поднимает сервер с 'живым' сокетом (адрес сразу доступен), окно программы — во вкладку Chrome."""
    global _PORT
    try:
        from . import observer
        observer.start_watcher()
    except Exception:
        pass
    start = port or pick_port()
    last_err = None
    for candidate in range(start, start + 30):
        try:
            srv = make_server("127.0.0.1", candidate, app, threaded=True)
            port = candidate
            break
        except OSError as e:
            last_err = e
    else:
        raise RuntimeError(f"не удалось занять порт: {last_err}")
    _PORT = port
    url = ui_url()
    if open_browser and os.environ.get("AVITO_NO_OPEN") != "1":
        # окно программы — во вкладке Chrome программы, а не в стандартном браузере
        def _open():
            try:
                from . import browser_bridge
                browser_bridge.open_ui_tab(url)
            except Exception:
                webbrowser.open(url)
        threading.Timer(1.0, _open).start()
    print(f"[UI] {url}", flush=True)
    srv.serve_forever()
