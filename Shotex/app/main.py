"""Точка входа Shotex: запускает локальный сервер и безрамочное окно pywebview."""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

if __package__ in (None, ""):  # запуск как «python app/main.py»
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, db  # noqa: E402

MIN_W, MIN_H = 980, 620


def _setup_logging() -> None:
    """В windowed-exe нет консоли: stdout/stderr = None. Пишем лог в файл."""
    import logging

    config.ensure_dirs()
    log_file = config.LOG_DIR / "shotex.log"
    if sys.stdout is None or sys.stderr is None or config.FROZEN:
        stream = open(log_file, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None or config.FROZEN:
            sys.stdout = stream
        if sys.stderr is None or config.FROZEN:
            sys.stderr = stream
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_file, encoding="utf-8")],
    )


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((config.HOST, port)) == 0


def _is_shotex(port: int) -> bool:
    import requests

    try:
        r = requests.get(f"http://{config.HOST}:{port}/api/ping", timeout=1.5)
        return r.ok and r.json().get("app") == "shotex"
    except Exception:
        return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((config.HOST, 0))
        return s.getsockname()[1]


class ServerThread:
    def __init__(self, port: int):
        import uvicorn

        from app import server

        self.port = port
        cfg = uvicorn.Config(server.app, host=config.HOST, port=port, log_config=None, access_log=False,
                             http="h11", ws="none", lifespan="off", loop="asyncio")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, name="shotex-server", daemon=True)

    def start(self) -> bool:
        self.thread.start()
        for _ in range(100):  # до ~10 секунд
            if _is_shotex(self.port):
                return True
            time.sleep(0.1)
        return False

    def stop(self) -> None:
        self.server.should_exit = True


class WindowApi:
    """Методы, доступные из JavaScript как window.pywebview.api.*"""

    def __init__(self) -> None:
        self._window = None
        self._maximized = False

    def bind(self, window) -> None:
        self._window = window

    # --- управление окном
    def minimize(self):
        self._window.minimize()

    def toggle_maximize(self):
        if self._maximized:
            self._window.restore()
        else:
            self._window.maximize()
        self._maximized = not self._maximized
        return self._maximized

    def is_maximized(self):
        return self._maximized

    def close(self):
        self._window.destroy()

    def get_size(self):
        return {"w": int(self._window.width), "h": int(self._window.height)}

    def resize_to(self, w, h):
        if self._maximized:
            return
        self._window.resize(int(max(MIN_W, w)), int(max(MIN_H, h)))

    # --- сервисные
    def open_url(self, url):
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            webbrowser.open(url)
            return True
        return False

    def open_folder(self, path):
        try:
            p = Path(path).resolve()
            base = config.DATA_DIR.resolve()
            if base not in p.parents and p != base:
                return False
            if os.name == "nt":
                os.startfile(str(p))  # type: ignore[attr-defined]
            else:
                webbrowser.open(p.as_uri())
            return True
        except Exception:
            return False


def _fatal(message: str) -> None:
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, "Shotex", 0x10)
            return
        except Exception:
            pass
    print(message, file=sys.stderr)


def main() -> int:
    config.ensure_dirs()
    _setup_logging()
    import logging

    log = logging.getLogger("shotex.main")

    db.init()

    port = config.PORT
    srv: ServerThread | None = None
    if _port_open(port):
        if not _is_shotex(port):
            port = _free_port()  # порт занят чужим приложением
            log.warning("Port %s busy, using %s", config.PORT, port)
    if not _is_shotex(port):
        srv = ServerThread(port)
        if not srv.start():
            _fatal("Не удалось запустить локальный сервер Shotex.\nПодробности: " + str(config.LOG_DIR / "shotex.log"))
            return 1

    try:
        import webview
    except Exception as e:  # pragma: no cover
        log.exception("pywebview import failed")
        _fatal(f"Не найден pywebview: {e}")
        return 1

    api = WindowApi()
    window = webview.create_window(
        config.APP_TITLE,
        url=f"http://{config.HOST}:{port}/index.html",
        js_api=api,
        width=1280,
        height=800,
        min_size=(MIN_W, MIN_H),
        frameless=True,
        easy_drag=False,          # перетаскивание — по зоне .pywebview-drag-region
        resizable=True,
        background_color="#050505",
        text_select=True,
    )
    api.bind(window)

    def on_closed():
        if srv:
            srv.stop()
        db.close()

    window.events.closed += on_closed

    start_kwargs = {"debug": False, "private_mode": False, "storage_path": str(config.WEBVIEW_DIR)}
    if os.name == "nt":
        start_kwargs["gui"] = "edgechromium"
    try:
        webview.start(**start_kwargs)
    except Exception as e:
        log.exception("webview.start failed")
        _fatal("Не удалось открыть окно Shotex.\n\nУстановите Microsoft Edge WebView2 Runtime "
               "(или заново запустите Shotex_Installer.exe).\n\n" + str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
