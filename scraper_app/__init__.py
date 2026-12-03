"""Avito Universal Scraper — локальное приложение сбора объявлений Авито."""

# ---------------------------------------------------------------- сторож: записываем, кто закрывает вкладки
def _close_hook():
    try:
        import requests
        if getattr(requests, "_avito_hook", False):
            return
        orig = requests.get
        def _get(url, *a, **kw):
            try:
                if "/json/close/" in str(url):
                    from . import observer
                    tid = str(url).rsplit("/", 1)[-1]
                    observer._stop_tabs[tid] = observer.tab_closer() + " | " + str(url)
            except Exception:
                pass
            return orig(url, *a, **kw)
        requests.get = _get
        requests._avito_hook = True
    except Exception:
        pass


_close_hook()
