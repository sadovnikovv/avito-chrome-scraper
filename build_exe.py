# -*- coding: utf-8 -*-
"""Сборка одного .exe (PyInstaller). Результат: dist/AvitoScraper.exe

    python build_exe.py

На компьютере пользователя при первом запуске .exe сам докачивает Chromium
Playwright (~150 МБ, нужен интернет один раз).
"""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP = ROOT / "scraper_app"
HIDDEN = [
    "selenium", "selenium.webdriver", "requests",
    "openpyxl", "flask", "jinja2", "werkzeug", "tkinter",
]
ADD_DATA = [
    (str(APP / "ui"), "ui"),
]


def main():
    dist = ROOT / "dist"
    build = ROOT / "build"
    for d in (dist, build):
        shutil.rmtree(d, ignore_errors=True)
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "AvitoScraper",
        "--distpath", str(dist), "--workpath", str(build), "--specpath", str(build),
        "--paths", str(ROOT),
    ]
    icon = APP / "ui" / "icon.ico"
    if icon.exists():
        args += ["--icon", str(icon)]
    for m in HIDDEN:
        args += ["--hidden-import", m]
    for src, dst in ADD_DATA:
        args += ["--add-data", f"{src}{';' if sys.platform == 'win32' else ':'}{dst}"]
    args.append(str(APP / "main.py"))
    print(" ".join(args))
    r = subprocess.run(args, cwd=ROOT)
    if r.returncode == 0:
        exe = dist / ("AvitoScraper.exe" if sys.platform == "win32" else "AvitoScraper")
        print(f"\nГотово: {exe}  ({exe.stat().st_size / 1024 ** 2:.0f} МБ)")
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
