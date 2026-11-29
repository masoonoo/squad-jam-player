from __future__ import annotations

import logging
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pystray
import uvicorn
import webview
from PIL import Image

from config import settings
from main import app

logger = logging.getLogger("squad_jam.desktop")

HOST = "127.0.0.1"
PORT = 8000
APP_URL = f"http://{HOST}:{PORT}"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "SquadJamPlayer"


def resource_path(rel_path: str) -> Path:
    """Resolve asset paths both when running from source and inside PyInstaller bundle."""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    else:
        base = Path(__file__).resolve().parent
    return base / rel_path


def _load_tray_image() -> Image.Image:
    for rel in ("assets/icon.png", "assets/icon.ico"):
        candidate = resource_path(rel)
        if candidate.is_file():
            try:
                return Image.open(candidate).convert("RGBA")
            except Exception:
                pass
    return Image.new("RGBA", (64, 64), (29, 185, 84, 255))


def _is_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _wait_for_server(url: str, timeout_sec: float = 15.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/auth/status", timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        return f'"{exe}" --tray'
    exe = Path(sys.executable).resolve()
    pythonw = exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.is_file() else exe
    script = Path(__file__).resolve()
    return f'"{runner}" "{script}" --tray'


def is_autostart_enabled() -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            return bool(val)
    except Exception:
        return False


def set_autostart(enabled: bool) -> None:
    try:
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH) as key:
            if enabled:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
                except FileNotFoundError:
                    pass
    except Exception as exc:
        logger.warning("Failed to update Windows autostart registry key: %s", exc)


class DiscordPresenceWorker:
    """Non-blocking background Discord Rich Presence updater."""

    def __init__(self, client_id: str) -> None:
        self.client_id = client_id
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._stop = False
        self._latest: dict[str, Any] | None = None
        self._rpc: Any = None
        self._next_connect_try = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def update(self, title: str, artist: str, is_playing: bool, remaining_sec: float = 0.0) -> None:
        with self._lock:
            self._latest = {
                "title": (title or "").strip(),
                "artist": (artist or "").strip(),
                "is_playing": bool(is_playing),
                "remaining_sec": float(remaining_sec or 0.0),
                "ts": time.time(),
            }
        self._event.set()

    def stop(self) -> None:
        self._stop = True
        self._event.set()
        try:
            if self._rpc is not None:
                self._rpc.close()
        except Exception:
            pass

    def _run(self) -> None:
        while not self._stop:
            self._event.wait(timeout=5.0)
            self._event.clear()
            if self._stop:
                break

            with self._lock:
                payload = self._latest
            if not payload:
                continue

            now = time.time()
            if self._rpc is None:
                if now < self._next_connect_try:
                    continue
                try:
                    from pypresence import Presence

                    rpc = Presence(self.client_id)
                    rpc.connect()
                    self._rpc = rpc
                except Exception:
                    self._rpc = None
                    self._next_connect_try = now + 30.0
                    continue

            try:
                title = payload["title"]
                artist = payload["artist"]
                if not title:
                    self._rpc.clear()
                    continue
                status_text = "Listening" if payload["is_playing"] else "Paused"
                kwargs: dict[str, Any] = {
                    "details": title[:120],
                    "state": f"{status_text} · {artist or 'Squad Jam'}"[:120],
                }
                if payload["is_playing"] and payload["remaining_sec"] > 0:
                    kwargs["end"] = int(now + payload["remaining_sec"])
                self._rpc.update(**kwargs)
            except Exception:
                try:
                    self._rpc.close()
                except Exception:
                    pass
                self._rpc = None
                self._next_connect_try = now + 30.0


class DesktopApi:
    """JS-accessible API exposed at window.pywebview.api."""

    def __init__(self, rpc_worker: DiscordPresenceWorker) -> None:
        self._rpc = rpc_worker
        self._window: webview.Window | None = None
        self._tray_icon: pystray.Icon | None = None
        self._mode_lock = threading.Lock()
        self.mini_mode: bool = False

    def attach(self, window: webview.Window, tray_icon: pystray.Icon | None = None) -> None:
        self._window = window
        self._tray_icon = tray_icon

    def update_presence(
        self,
        title: str = "",
        artist: str = "",
        is_playing: bool = False,
        remaining_sec: float = 0.0,
    ) -> bool:
        self._rpc.update(title, artist, is_playing, remaining_sec)
        return True

    def toggle_mini_mode(self) -> bool:
        win = self._window
        if win is None:
            return False
        with self._mode_lock:
            self.mini_mode = not self.mini_mode
            target_mini = self.mini_mode

        try:
            win.show()
            win.restore()
            if target_mini:
                win.resize(380, 130)
                win.on_top = True
                win.evaluate_js("window.setMiniMode && window.setMiniMode(true);")
            else:
                win.on_top = False
                win.resize(1280, 820)
                win.evaluate_js("window.setMiniMode && window.setMiniMode(false);")
        except Exception as exc:
            logger.warning("Failed to switch mini-mode: %s", exc)

        if self._tray_icon is not None:
            try:
                self._tray_icon.update_menu()
            except Exception:
                pass
        return target_mini


def _eval_desktop_action(window: webview.Window, action_name: str) -> None:
    try:
        window.evaluate_js(
            f"window.squadDesktopAction && window.squadDesktopAction({action_name!r});"
        )
    except Exception:
        pass


def _register_global_hotkeys(window: webview.Window, api: DesktopApi) -> None:
    try:
        import keyboard
    except Exception as exc:
        logger.warning("Global hotkeys unavailable (keyboard import failed): %s", exc)
        return

    try:
        keyboard.add_hotkey("ctrl+alt+space", lambda: _eval_desktop_action(window, "toggle_play"))
        keyboard.add_hotkey("ctrl+alt+right", lambda: _eval_desktop_action(window, "next"))
        keyboard.add_hotkey("ctrl+alt+up", lambda: _eval_desktop_action(window, "vol_up"))
        keyboard.add_hotkey("ctrl+alt+down", lambda: _eval_desktop_action(window, "vol_down"))
        keyboard.add_hotkey("ctrl+alt+m", api.toggle_mini_mode)
    except Exception as exc:
        logger.warning("Failed to register global hotkeys (try running as Admin): %s", exc)


def _cleanup_hotkeys() -> None:
    try:
        import keyboard

        keyboard.unhook_all_hotkeys()
    except Exception:
        pass


def main() -> None:
    start_in_tray = "--tray" in sys.argv[1:]
    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None

    if not _is_port_open(HOST, PORT):
        config = uvicorn.Config(app, host=HOST, port=PORT, log_level="warning")
        server = uvicorn.Server(config)
        server_thread = threading.Thread(target=server.run, daemon=True)
        server_thread.start()
        _wait_for_server(APP_URL)

    force_quit = False
    tray_icon: pystray.Icon | None = None
    rpc_worker = DiscordPresenceWorker(settings.discord_client_id)
    api = DesktopApi(rpc_worker)

    window = webview.create_window(
        "Squad Jam Player",
        APP_URL,
        js_api=api,
        width=1280,
        height=820,
        min_size=(360, 120),
        hidden=start_in_tray,
        background_color="#0f0f13",
    )

    def _on_closing() -> bool:
        if force_quit:
            return True
        try:
            window.hide()
        except Exception:
            pass
        return False

    window.events.closing += _on_closing

    def _open_player(_icon=None, _item=None) -> None:
        try:
            window.show()
            window.restore()
        except Exception:
            pass

    def _toggle_autostart(_icon=None, _item=None) -> None:
        set_autostart(not is_autostart_enabled())
        if tray_icon is not None:
            try:
                tray_icon.update_menu()
            except Exception:
                pass

    def _quit_app(_icon=None, _item=None) -> None:
        nonlocal force_quit
        force_quit = True
        if tray_icon is not None:
            try:
                tray_icon.stop()
            except Exception:
                pass
        try:
            window.destroy()
        except Exception:
            pass

    tray_menu = pystray.Menu(
        pystray.MenuItem("Открыть плеер", _open_player, default=True),
        pystray.MenuItem(
            "Мини-плеер поверх окон",
            lambda _i, _it: api.toggle_mini_mode(),
            checked=lambda _it: api.mini_mode,
        ),
        pystray.MenuItem("Play / Pause", lambda _i, _it: _eval_desktop_action(window, "toggle_play")),
        pystray.MenuItem("Следующий трек", lambda _i, _it: _eval_desktop_action(window, "next")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Запускать с Windows (в трее)",
            _toggle_autostart,
            checked=lambda _it: is_autostart_enabled(),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", _quit_app),
    )

    tray_icon = pystray.Icon(
        "SquadJamPlayer",
        _load_tray_image(),
        "Squad Jam Player",
        menu=tray_menu,
    )
    api.attach(window, tray_icon)

    def _on_started() -> None:
        _register_global_hotkeys(window, api)
        tray_thread = threading.Thread(target=tray_icon.run, daemon=True)
        tray_thread.start()

    ico_file = resource_path("assets/icon.ico")
    icon_arg = str(ico_file) if ico_file.is_file() else None

    try:
        webview.start(_on_started, icon=icon_arg)
    finally:
        force_quit = True
        rpc_worker.stop()
        if tray_icon is not None:
            try:
                tray_icon.stop()
            except Exception:
                pass
        _cleanup_hotkeys()
        if server is not None:
            server.should_exit = True
        if server_thread is not None and server_thread.is_alive():
            server_thread.join(timeout=2.0)


if __name__ == "__main__":
    main()
