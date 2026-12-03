# -*- coding: utf-8 -*-
"""Точка входа приложения (и точка входа PyInstaller).

В сборке поддерживаются два режима запуска:
  AvitoScraper.exe                 -- окно-контроллер (кнопки «Открыть браузер» / «Начать сбор»)
  AvitoScraper.exe --web-ui        -- только локальный веб-интерфейс в браузере
Окно-контроллер запускает сервер отдельным процессом того же .exe (--web-ui),
поэтому его легко запустить, если основной процесс «завис» на подготовке.
"""
import io
import os
import sys

TITLE = "Avito Scraper"


def _log_path():
    import tempfile
    try:
        from scraper_app import paths
        return paths.logs_dir() / "app.log"
    except Exception:
        return tempfile.gettempdir() + "\\avito_scraper.log"


def _fix_console_encoding():
    import pathlib  # noqa: F401
    if sys.stdout is None or sys.stderr is None:
        try:
            f = open(_log_path(), "a", encoding="utf-8", buffering=1)
            if sys.stdout is None:
                sys.stdout = f
            if sys.stderr is None:
                sys.stderr = f
            return
        except Exception:
            pass
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            setattr(sys, name, io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace", line_buffering=True))
        except Exception:
            pass


def _pick_port():
    import socket
    for port in range(8765, 8790):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_web_ui():
    from scraper_app import server
    server.serve(open_browser=False, port=int(os.environ.get("AVITO_PORT") or _pick_port()))


def show_controller():
    """Окно-контроллер с двумя кнопками; сервер работает в дочернем процессе."""
    import subprocess
    import threading
    import time
    import webbrowser
    import urllib.request
    import tkinter as tk
    from tkinter import messagebox

    exe = sys.executable
    # окно-контроллер 2-in-1 заменено одним процессом: сервер сам открывает вкладку в Chrome
    port = _pick_port()
    token = ""  # токен берётся из папки данных (server._load_or_make_token)
    env = dict(os.environ, AVITO_PORT=str(port), AVITO_NO_OPEN="0")
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    child = subprocess.Popen([exe, "--web-ui"], env=env, creationflags=flags)
    url = f"http://127.0.0.1:{port}/?token={token}"
    api = f"http://127.0.0.1:{port}/api/status?token={token}"

    def call(path, body=None):
        import json as js
        data = js.dumps(body or {}).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}?token={token}", data=data,
                                     headers={"Content-Type": "application/json", "X-Token": token})
        with urllib.request.urlopen(req, timeout=30) as r:
            return js.loads(r.read().decode("utf-8"))

    def wait_server():
        for i in range(600):  # до 2 минут: при первом запуске браузер может скачиваться
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/static/app.js", timeout=1)
                return True
            except Exception:
                time.sleep(0.2)
        return False

    root = tk.Tk()
    root.title(TITLE)
    root.geometry("520x330+120+120")
    root.resizable(False, False)
    root.configure(bg="#f4f6fb")
    root.attributes("-topmost", True)

    tk.Label(root, text=TITLE, font=("Segoe UI", 16, "bold"), bg="#f4f6fb", fg="#0f172a").pack(pady=(16, 2))
    tk.Label(root, text="1. Откройте браузер и настройте поиск на Авито.\n"
                        "Если Авито покажет проверку — пройдите её в этом окне.\n"
                        "2. Нажмите «Начать сбор» — соберутся все страницы выдачи.",
             font=("Segoe UI", 10), bg="#f4f6fb", fg="#64748b", justify="center").pack(pady=(0, 10))

    status_var = tk.StringVar(value="Запускаю программу…")
    busy = {"v": False}
    btn = dict(font=("Segoe UI", 10, "bold"), width=40, relief="flat", cursor="hand2", pady=7)

    b_open = tk.Button(root, text="1. Открыть браузер", state="disabled", bg="#e0e7ff", fg="#1e3a8a", **btn)
    b_open.pack(pady=2)
    b_start = tk.Button(root, text="2. Начать сбор", state="disabled", bg="#2563eb", fg="white",
                        activebackground="#1d4ed8", **btn)
    b_start.pack(pady=2)
    b_ui = tk.Button(root, text="Окно программы (прогресс, файлы)", state="disabled", bg="white", fg="#0f172a", **btn)
    b_ui.pack(pady=2)
    tk.Label(root, textvariable=status_var, font=("Segoe UI", 9), bg="#f4f6fb",
             fg="#475569", wraplength=470, justify="center").pack(pady=(8, 0))

    def enable():
        for b in (b_open, b_start, b_ui):
            b.configure(state="normal")
        status_var.set("Готово")

    def on_open():
        def work():
            busy["v"] = True
            status_var.set("Открываю браузер (при первом запуске может скачиваться ~150 МБ)…")
            try:
                call("/api/browser/open", {"proxy": ""})
                status_var.set("Браузер открыт. Настройте поиск на Авито и вернитесь сюда.")
            except Exception as e:  # noqa: BLE001
                status_var.set("Не удалось открыть браузер: " + str(e)[:160])
                messagebox.showerror(TITLE, "Не удалось открыть браузер:\n" + str(e))
            busy["v"] = False
        threading.Thread(target=work, daemon=True).start()

    def on_start():
        def work():
            busy["v"] = True
            status_var.set("Запускаю сбор…")
            try:
                r = call("/api/start", {"pages": 0, "fetch_cards": True, "proxy": ""})
                status_var.set(r.get("error") or "Сбор запущен. Откройте «Окно программы» для прогресса.")
            except Exception as e:  # noqa: BLE001
                status_var.set("Ошибка запуска: " + str(e)[:160])
            busy["v"] = False
        threading.Thread(target=work, daemon=True).start()

    b_open.configure(command=on_open)
    b_start.configure(command=on_start)
    b_ui.configure(command=lambda: webbrowser.open(url))

    def on_close():
        try:
            call("/api/shutdown", {})
        except Exception:
            pass
        try:
            child.terminate()
        except Exception:
            pass
        root.destroy()
        os._exit(0)

    root.protocol("WM_DELETE_WINDOW", on_close)

    def boot():
        status_var.set("Запускаю программу… (первый запуск: скачивание браузера)")
        ok = wait_server()
        if not ok:
            status_var.set("Не удалось запустить внутренний сервер. Журнал: " + str(_log_path()))
            return
        status_var.set("Программа готова")
        enable()

    threading.Thread(target=boot, daemon=True).start()
    root.mainloop()


def main():
    _fix_console_encoding()
    if "--web-ui" in sys.argv:
        run_web_ui()
        return
    show_controller()


if __name__ == "__main__":
    main()
