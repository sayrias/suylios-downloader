"""
Suylios Downloader - Main Application Entry Point.

Launches a frameless PyWebView window with a JavaScript-callable Bridge
API that exposes download management, settings, and OS interaction.
"""

import json
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Optional
import multiprocessing
multiprocessing.freeze_support()

# ---------------------------------------------------------------------------
# Linux: Display / GUI backend ortamı — GUI importlarından ÖNCE ayarlanmalı
# ---------------------------------------------------------------------------
if sys.platform.startswith("linux"):
    # Wayland oturumunda GTK hata 71 (EPROTO) verebilir.
    # GDK_BACKEND=x11 → GTK'yı X11/XWayland'a zorla (Wayland uyumlu).
    if "GDK_BACKEND" not in os.environ:
        os.environ["GDK_BACKEND"] = "x11"
    # Qt xcb platformunu zorunlu kıl (WebEngine için gerekli).
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "xcb"
    # NVIDIA/Wayland + XWayland üzerinde QtWebEngine (Chromium) GBM desteklemediğinde
    # Vulkan'a düşüp "Compositor returned null texture" beyaz ekran flaşı ("pır pır")
    # ve shader önbelleği çökmesine yol açabiliyor. GPU compositing/process devre dışı
    # bırakılarak kararlı Skia yazılım tarayıcısı kullanılır (kullanıcı bayrağı varsa korunur).
    _flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    if "--disable-gpu" not in _flags and "--enable-gpu" not in _flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (f"{_flags} --disable-gpu").strip()
    # Wayland uyarılarını sustur ve WebKit2GTK NVIDIA/GBM render siyah ekranını önle
    # NOT: WEBKIT_DISABLE_DMABUF_RENDERER=1 GPU kompozitlemesini ve akıcı kaydırmayı
    # tamamen kapattığı için (~35 FPS takılma) yerine SHM geri düşüşü kullanılır.
    os.environ.setdefault("QT_LOGGING_RULES", "*.warning=false")
    if "WEBKIT_DISABLE_DMABUF_RENDERER" not in os.environ:
        os.environ.setdefault("WEBKIT_DMABUF_RENDERER_FORCE_SHM", "1")

# ---------------------------------------------------------------------------
# Intercept -m for submodule execution (fixes gallery-dl/yt-dlp subprocesses)
# ---------------------------------------------------------------------------
if len(sys.argv) >= 3 and sys.argv[1] == "-m":
    import importlib.metadata as _im
    import runpy

    if not getattr(_im, "_suylios_meta_shim", False):
        _orig_version = _im.version
        _orig_distribution = _im.distribution
        _meta_aliases = {
            "cyberdrop-dl-patched": ("cyberdrop-dl",),
            "cyberdrop_dl_patched": ("cyberdrop-dl",),
            "async-mega-py": ("async-mega.py",),
            "async-mega.py": ("async-mega-py",),
        }

        def _compat_version(name: str) -> str:
            try:
                return _orig_version(name)
            except _im.PackageNotFoundError:
                for alt in _meta_aliases.get(name.lower(), ()):
                    try:
                        return _orig_version(alt)
                    except _im.PackageNotFoundError:
                        pass
                if name.lower() in _meta_aliases:
                    return "0.0.0"
                raise

        def _compat_distribution(name: str):
            try:
                return _orig_distribution(name)
            except _im.PackageNotFoundError:
                for alt in _meta_aliases.get(name.lower(), ()):
                    try:
                        return _orig_distribution(alt)
                    except _im.PackageNotFoundError:
                        pass
                raise

        _im.version = _compat_version
        _im.distribution = _compat_distribution
        _im._suylios_meta_shim = True

    module_name = sys.argv[2]
    sys.argv = [sys.argv[0]] + sys.argv[3:]
    runpy.run_module(module_name, run_name="__main__", alter_sys=True)
    sys.exit(0)


# ---------------------------------------------------------------------------
# Ensure `from src.*` imports work when running as `python src/main.py`
# ---------------------------------------------------------------------------
_project_root = str(Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

try:
    import webview
except ImportError:
    if getattr(sys, "frozen", False):
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("Eksik Bileşen / Critical Error", "pywebview veya GUI motoru yüklenemedi. Lütfen uygulamayı yeniden kurun veya eksik DLL'leri kontrol edin.")
        except Exception:
            print("CRITICAL: pywebview module or its GUI dependencies are missing in frozen build.")
        sys.exit(1)

    _venv_win = Path(_project_root) / "venv" / "Scripts" / "python.exe"
    _venv_unix = Path(_project_root) / "venv" / "bin" / "python"
    _venv_py = _venv_win if _venv_win.is_file() else (_venv_unix if _venv_unix.is_file() else None)
    if _venv_py and os.path.normcase(sys.executable) != os.path.normcase(str(_venv_py)):
        print("🔄 Sanal ortam (venv) algılandı, venv ile yeniden başlatılıyor...")
        _main_script = str(Path(__file__).resolve())
        sys.exit(subprocess.call([str(_venv_py), _main_script, *sys.argv[1:]]))
    else:
        print("📦 'pywebview' veya bağımlılıklar eksik! Akıllı modla yükleniyor (--prefer-binary)...")
        subprocess.run([sys.executable, "-m", "pip", "install", "--only-binary", ":all:", "Pillow"], check=False)
        cmd = [sys.executable, "-m", "pip", "install", "--prefer-binary", "-r", str(Path(_project_root) / "requirements.txt")]
        if subprocess.run(cmd).returncode != 0:
            print("⚠️ Python 3.14 Pillow/C derleme çakışması algılandı, doğrudan hazır paketlerle kuruluyor...")
            core_pkgs = ["pywebview", "yt-dlp", "gallery-dl", "requests", "aiohttp", "beautifulsoup4", "lxml", "curl_cffi", "pystray", "olefile", "zstandard"]
            if os.name == "nt": core_pkgs.append("pythonnet")
            subprocess.run([sys.executable, "-m", "pip", "install", "--prefer-binary", *core_pkgs], check=False)
            subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "cyberdrop-dl"], check=False)
        import webview

from src.config import config
from src.engine.download_manager import DownloadManager

# ---------------------------------------------------------------------------
# Fix Windows console encoding – prevents UnicodeEncodeError crashes
# in background threads (e.g. yt-dlp progress hooks with non-Latin chars)
# ---------------------------------------------------------------------------
if os.name == "nt":
    import io
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    else:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    else:
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def _setup_logging() -> Path | None:
    """Configure file + console logging.

    Log location:
    - Portable mode  → <app_dir>/logs/<YYYY-MM-DD>/<YYYY-MM-DD>.log
    - Installed/EXE  → %LOCALAPPDATA%/Programs/Suylios Downloader/logs/<date>/<date>.log
    - Development    → <project_root>/logs/<date>/<date>.log

    Returns the Path of the log file (or None on failure).
    """
    from datetime import date as _date

    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    date_str = _date.today().strftime("%Y-%m-%d")

    # Determine log root directory
    log_root: Path | None = None
    try:
        is_frozen = getattr(sys, "frozen", False)
        exe_dir = Path(sys.executable).resolve().parent if is_frozen else Path(__file__).resolve().parent.parent

        portable_flag = exe_dir / "portable.flag"
        setup_flag = exe_dir / "installed_by_setup.flag"
        in_program_files = "program files" in str(exe_dir).lower()

        if portable_flag.exists() and not setup_flag.exists() and not in_program_files:
            # Portable: logs next to the exe
            log_root = exe_dir / "logs"
        elif os.name == "nt":
            local = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
            log_root = Path(local) / "Programs" / "Suylios Downloader" / "logs"
        elif sys.platform == "darwin":
            log_root = Path.home() / "Library" / "Logs" / "Suylios Downloader"
        else:
            # Linux: ana proje/uygulama klasörünü kirletmemek için XDG state/data dizinini kullan
            xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
            log_root = Path(xdg_state) / "Suylios Downloader" / "logs"
    except Exception:
        pass

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]

    log_file: Path | None = None
    if log_root:
        try:
            day_dir = log_root / date_str
            day_dir.mkdir(parents=True, exist_ok=True)
            log_file = day_dir / f"{date_str}.log"
            fh = logging.handlers.RotatingFileHandler(
                str(log_file),
                maxBytes=10 * 1024 * 1024,   # 10 MB
                backupCount=5,
                encoding="utf-8",
                errors="replace",
            )
            fh.setFormatter(logging.Formatter(fmt))
            fh.setLevel(logging.DEBUG)
            handlers.append(fh)

            # Clean up logs older than 30 days (non-blocking background thread)
            def _cleanup_old_logs(root_dir: Path) -> None:
                try:
                    import time as _time
                    import shutil as _shutil
                    cutoff = _time.time() - 30 * 86400
                    for day_folder in root_dir.iterdir():
                        if day_folder.is_dir():
                            try:
                                if day_folder.stat().st_mtime < cutoff:
                                    _shutil.rmtree(str(day_folder), ignore_errors=True)
                            except Exception:
                                pass
                except Exception:
                    pass
            threading.Thread(target=_cleanup_old_logs, args=(log_root,), daemon=True).start()
        except Exception as _log_err:
            print(f"[UYARI] Log dosyası oluşturulamadı: {_log_err}")

    logging.basicConfig(
        level=logging.DEBUG,
        format=fmt,
        handlers=handlers,
    )
    for _noisy in ("PIL", "urllib3", "charset_normalizer", "asyncio", "curl_cffi"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)
    return log_file


_log_file_path = _setup_logging()
logger = logging.getLogger("suylios")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

APP_NAME = "Suylios Downloader"
APP_VERSION = "2.1.0"
APP_GITHUB = "https://github.com/sayrias/suylios-downloader"
SINGLE_INSTANCE_PORT = 58942

_THEME_BG_COLORS: dict[str, str] = {
    "suylios": "#0a0a0f",
    "basit-beyaz": "#f8fafc",
    "basit-koyu": "#121214",
    "matrix": "#050f05",
    "blood": "#120505",
    "sunset": "#160812",
}


def _get_theme_bg_color(theme_id: Optional[str] = None) -> str:
    """Return initial window/page background hex matching the configured theme."""
    tid = str(theme_id or config.get("theme", "basit-beyaz") or "basit-beyaz").strip()
    if tid in _THEME_BG_COLORS:
        return _THEME_BG_COLORS[tid]
    if tid.startswith("custom_"):
        for custom in config.get("custom_themes", []) or []:
            if isinstance(custom, dict) and custom.get("id") == tid:
                colors = custom.get("colors") or {}
                bg = colors.get("bgPrimary")
                if isinstance(bg, str) and bg.startswith("#"):
                    return bg
                base = str(custom.get("base", "basit-beyaz"))
                return _THEME_BG_COLORS.get(base, "#f8fafc")
    return "#f8fafc"

# ---------------------------------------------------------------------------
# UI path resolution
# ---------------------------------------------------------------------------


def _resolve_ui_path() -> str:
    """Return the absolute path to the ``index.html`` of the frontend.

    When frozen (Nuitka / PyInstaller) the UI lives next to the
    executable.  In development mode it lives relative to the project
    root.
    """
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent
    else:
        root = Path(__file__).resolve().parent.parent

    # Check common locations
    candidates = []
    if hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "ui" / "index.html")
    candidates.extend([
        # Development layout: src/ui/index.html
        Path(__file__).resolve().parent / "ui" / "index.html",
        root / "ui" / "index.html",
        root / "src" / "ui" / "index.html",
        root / "frontend" / "dist" / "index.html",
        root / "frontend" / "index.html",
        root / "dist" / "index.html",
        root / "index.html",
    ])
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    # Fallback – return a path even if it does not yet exist so that
    # pywebview shows its own error page instead of crashing.
    default = Path(__file__).resolve().parent / "ui" / "index.html"
    logger.warning("UI file not found – expected at %s", default)
    return str(default)


# ---------------------------------------------------------------------------
# Bridge API
# ---------------------------------------------------------------------------


class Bridge:
    """JavaScript ↔ Python bridge exposed to the PyWebView frontend.

    Every public method (no leading ``_``) is callable from JavaScript
    via ``window.pywebview.api.<method>(...)``.
    """

    def __init__(self) -> None:
        self._dm = DownloadManager()
        self._window: Optional[webview.Window] = None
        self._tray_icon = None
        self._force_quit = False
        self._auto_shutdown_mode: str = ""  # "" | "shutdown" | "sleep"
        self._clipboard_lock = threading.Lock()
        self._latest_clipboard_text: str = ""
        self._last_seen_clipboard: str = ""
        self._last_auto_clipboard_url: str = ""
        self._wl_watch_proc: Optional[subprocess.Popen] = None
        self._wl_watch_active: bool = False

    def set_window(self, window: webview.Window) -> None:
        """Store a reference to the host window (called once at start)."""
        self._window = window

    # ------------------------------------------------------------------
    # Download management
    # ------------------------------------------------------------------

    def add_download(
        self, url: str, format_type: str = "auto", quality: str = "best",
        start_time: str = "", end_time: str = "",
        embed_metadata: bool = True, download_subtitles: bool = False,
        keep_original: bool = False,
        compress_archive: bool = False, compress_format: str = "zip",
    ) -> dict[str, Any]:
        """Enqueue a new download and return its task snapshot."""
        try:
            task = self._dm.add_task(
                url=url, format_type=format_type, quality=quality,
                start_time=start_time, end_time=end_time,
                embed_metadata=embed_metadata,
                download_subtitles=download_subtitles,
                keep_original=keep_original,
                compress_archive=compress_archive,
                compress_format=compress_format,
            )
            return {"ok": True, "task": task.to_dict()}
        except Exception as exc:
            logger.error("add_download failed: %s", exc, exc_info=True)
            return {"ok": False, "error": str(exc)}

    def pause_download(self, task_id: str) -> dict[str, Any]:
        success = self._dm.pause_task(task_id)
        return {"ok": success}

    def resume_download(self, task_id: str) -> dict[str, Any]:
        success = self._dm.resume_task(task_id)
        return {"ok": success}

    def cancel_download(self, task_id: str) -> dict[str, Any]:
        success = self._dm.cancel_task(task_id)
        return {"ok": success}

    def remove_download(self, task_id: str) -> dict[str, Any]:
        success = self._dm.remove_task(task_id)
        return {"ok": success}

    def retry_download(self, task_id: str) -> dict[str, Any]:
        """Re-queue a completed, errored, or cancelled task for another download attempt."""
        success = self._dm.retry_task(task_id)
        return {"ok": success}

    def submit_download_password(self, task_id: str, password: str) -> dict[str, Any]:
        """Submit password for a password-protected download task and resume it."""
        success = self._dm.submit_password(task_id, password or "")
        return {"ok": success}

    def reorder_tasks(self, ids: list[str]) -> dict[str, Any]:
        self._dm.reorder_tasks(ids)
        return {"ok": True}

    def get_downloads(self) -> list[dict[str, Any]]:
        """Return snapshots of every download task."""
        return self._dm.get_all_tasks()

    def get_history(self) -> list[dict[str, Any]]:
        """Return download history list."""
        return config.get_history()

    def clear_history(self) -> dict[str, Any]:
        """Clear download history."""
        success = config.clear_history()
        return {"ok": success}

    def delete_history_item(self, item_id: str) -> dict[str, Any]:
        """Delete a single item from history."""
        success = config.delete_history_item(item_id)
        return {"ok": success}

    def show_desktop_notification(self, title: str, message: str) -> dict[str, Any]:
        """Show a native desktop notification (Windows PowerShell or Linux notify-send)."""
        try:
            if os.name == "nt":
                t_esc = str(title).replace("'", "''").replace("<", "&lt;").replace(">", "&gt;")
                m_esc = str(message).replace("'", "''").replace("<", "&lt;").replace(">", "&gt;")
                ps = f"""
                [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
                [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
                [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null

                $template = @"
                <toast>
                    <visual>
                        <binding template='ToastGeneric'>
                            <text>{t_esc}</text>
                            <text>{m_esc}</text>
                        </binding>
                    </visual>
                </toast>
"@
                $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
                $xml.LoadXml($template)
                $toast = New-Object Windows.UI.Notifications.ToastNotification $xml
                [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("Suylios Downloader").Show($toast)
                """
                subprocess.Popen(["powershell", "-NoProfile", "-Command", ps], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                try:
                    subprocess.Popen(["notify-send", "-a", "Suylios Downloader", title, message])
                except Exception:
                    pass
            return {"ok": True}
        except Exception as exc:
            logger.error("Failed to show notification: %s", exc)
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def get_settings(self) -> dict[str, Any]:
        d = config.as_dict()
        d["download_path"] = d.get("download_dir", "")
        d["subfolders"] = d.get("create_subfolders", True)
        conc = d.get("max_concurrent", d.get("concurrent_downloads", 3))
        if conc is None or int(conc) <= 0:
            conc = 3
        d["concurrent_downloads"] = int(conc)
        d["sequential_download"] = bool(d.get("sequential_download", False))
        if d["sequential_download"]:
            d["concurrent_downloads"] = 1
        seg_en, seg_conns, seg_mode = config.get_segmented_settings()
        d["segmented_download"] = seg_en
        d["segmented_connections"] = seg_conns
        d["segmented_mode"] = seg_mode
        d["deduplicate_media"] = bool(d.get("deduplicate_media", False))
        d["doh_provider"] = str(d.get("doh_provider", "disabled") or "disabled")
        d["dpi_mode"] = str(d.get("dpi_mode", "superonline_oob") or "superonline_oob")
        d["doh_custom_url"] = str(d.get("doh_custom_url", "") or "")
        try:
            from src.engine.dns_proxy import dns_proxy
            d["doh_proxy_status"] = dns_proxy.get_status()
        except Exception:
            d["doh_proxy_status"] = {"running": False, "port": 0, "http_proxy": ""}
        d["start_minimized"] = d.get("start_minimized", False)
        d["auto_start_windows"] = d.get("auto_start_windows", False)
        d["theme"] = d.get("theme", "basit-beyaz")
        return d

    def save_settings(self, settings_json: str) -> dict[str, Any]:
        """Accept a JSON string of settings, merge, and persist."""
        try:
            prev_auto = bool(config.get("clipboard_auto_download", False))
            incoming = json.loads(settings_json) if isinstance(settings_json, str) else settings_json
            key_map = {
                "download_path": "download_dir",
                "subfolders": "create_subfolders",
                "concurrent_downloads": "max_concurrent",
            }
            for key, value in incoming.items():
                if key == "segmented_connections":
                    value = config.clamp_segmented_connections(value)
                elif key == "segmented_mode":
                    value = config.normalize_segmented_mode(value)
                elif key == "segmented_download":
                    value = bool(value)
                elif key == "deduplicate_media":
                    value = bool(value)
                elif key == "doh_provider":
                    value = str(value or "disabled").strip().lower()
                elif key == "dpi_mode":
                    value = str(value or "superonline_oob").strip().lower()
                elif key == "doh_custom_url":
                    value = str(value or "").strip()
                mapped_key = key_map.get(key, key)
                config.set(mapped_key, value)
                config.set(key, value)
            config.save()
            if not prev_auto and bool(config.get("clipboard_auto_download", False)):
                cur_clip = (self.get_clipboard_text() or "").strip()
                with self._clipboard_lock:
                    if cur_clip:
                        self._last_seen_clipboard = cur_clip
            if "concurrent_downloads" in incoming or "max_concurrent" in incoming:
                new_conc = int(incoming.get("concurrent_downloads", incoming.get("max_concurrent", 3)))
                self._dm.update_max_concurrent(new_conc)
            if "auto_start_windows" in incoming:
                self._set_windows_autostart(bool(incoming["auto_start_windows"]))
            if any(k in incoming for k in ("doh_provider", "dpi_mode", "doh_custom_url")):
                try:
                    from src.engine.dns_proxy import dns_proxy
                    dns_proxy.configure(
                        str(config.get("doh_provider", "disabled") or "disabled"),
                        str(config.get("dpi_mode", "superonline_oob") or "superonline_oob"),
                        str(config.get("doh_custom_url", "") or ""),
                    )
                except Exception as doh_exc:
                    logger.warning("Embedded DoH proxy reconfigure failed: %s", doh_exc)
            return {"ok": True, "success": True}
        except Exception as exc:
            logger.error("save_settings failed: %s", exc)
            return {"ok": False, "success": False, "error": str(exc)}

    def _set_windows_autostart(self, enable: bool) -> None:
        """Register or unregister app from Windows startup registry."""
        if sys.platform != "win32":
            return
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
            app_name = "SuyliosDownloader"
            if enable:
                exe_path = sys.executable if getattr(sys, "frozen", False) else f'"{sys.executable}" "{Path(__file__).resolve()}"'
                winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, exe_path)
                logger.info("Windows autostart enabled: %s", exe_path)
            else:
                try:
                    winreg.DeleteValue(key, app_name)
                    logger.info("Windows autostart disabled.")
                except FileNotFoundError:
                    pass
            winreg.CloseKey(key)
        except Exception as exc:
            logger.warning("Failed to set Windows autostart: %s", exc)

    def set_window_background(self, theme_or_color: str) -> dict[str, Any]:
        """Keep native Qt/WebEngine or GTK/WebKit2 surface background synced with active theme."""
        try:
            raw = str(theme_or_color or "").strip()
            hex_color = raw if raw.startswith("#") else _get_theme_bg_color(raw)
            win = self._window
            native = getattr(win, "native", None) if win else None
            trigger = getattr(native, "_suylios_bg_trigger", None)
            if trigger is not None:
                trigger.emit(hex_color)
            elif sys.platform.startswith("linux") and win is not None:
                try:
                    import gi  # type: ignore
                    gi.require_version("Gtk", "3.0")
                    gi.require_version("WebKit2", "4.1")
                    from gi.repository import Gdk, GLib, Gtk, WebKit2  # type: ignore

                    def _find_wv(widget: Any) -> Any:
                        if isinstance(widget, WebKit2.WebView):
                            return widget
                        if isinstance(widget, Gtk.Container):
                            for child in widget.get_children():
                                found = _find_wv(child)
                                if found is not None:
                                    return found
                        return None

                    def _apply_gtk_bg() -> bool:
                        try:
                            rgba = Gdk.RGBA()
                            if rgba.parse(hex_color):
                                if native is not None and isinstance(native, Gtk.Widget):
                                    native.override_background_color(Gtk.StateFlags.NORMAL, rgba)
                                wv = _find_wv(native) if native is not None else None
                                if wv is not None:
                                    wv.set_background_color(rgba)
                        except Exception:
                            pass
                        return False

                    GLib.idle_add(_apply_gtk_bg)
                except Exception:
                    pass
            return {"ok": True, "color": hex_color}
        except Exception as exc:
            logger.debug("set_window_background skipped: %s", exc)
            return {"ok": False}

    def reset_settings(self) -> dict[str, Any]:
        """Reset all configuration to default values."""
        try:
            defaults = config.reset()
            self._dm.update_max_concurrent(defaults.get("max_concurrent", 3))
            # Map keys back to UI expected keys
            defaults["download_path"] = defaults.get("download_dir", "")
            defaults["subfolders"] = defaults.get("create_subfolders", True)
            defaults["concurrent_downloads"] = defaults.get("max_concurrent", 3)
            return {"ok": True, "success": True, "settings": defaults}
        except Exception as exc:
            logger.error("reset_settings failed: %s", exc)
            return {"ok": False, "success": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # OS interactions
    # ------------------------------------------------------------------

    def open_file_location(self, task_id: str) -> dict[str, Any]:
        """Open the folder containing the downloaded file in the OS
        file explorer."""
        try:
            filepath = ""
            if Path(task_id).exists():
                filepath = task_id
            else:
                task_dict = self._dm.get_task(task_id)
                if not task_dict:
                    hist = config.get_history()
                    task_dict = next((h for h in hist if h.get("id") == task_id), None)
                if task_dict:
                    filepath = task_dict.get("filename", "")
            
            if not filepath or not Path(filepath).exists():
                filepath = config.get_download_dir()
            folder = str(Path(filepath).parent) if Path(filepath).is_file() else filepath
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
            return {"ok": True}
        except Exception as exc:
            logger.error("open_file_location failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def convert_file(self, payload_json: str) -> dict[str, Any]:
        """Convert a media file using FFmpeg.
        
        Expects JSON with keys: filename, src_ext, dst_ext, data_url (base64 data URL).
        The converted file is saved in the Downloads folder.
        """
        import base64, json as _json, tempfile, uuid, shutil, time
        
        try:
            payload = _json.loads(payload_json)
            filename: str = payload.get("filename", "output")
            src_ext: str = payload.get("src_ext", "").lower()
            dst_ext: str = payload.get("dst_ext", "").lower()
            data_url: str = payload.get("data_url", "")

            if not data_url or not dst_ext:
                return {"success": False, "error": "Eksik parametre: data_url veya dst_ext yok"}

            if "," in data_url:
                data_url = data_url.split(",", 1)[1]
            raw_bytes = base64.b64decode(data_url)

            tmp_dir = Path(tempfile.gettempdir()) / "suylios_conv"
            tmp_dir.mkdir(exist_ok=True)
            uid = uuid.uuid4().hex[:8]
            src_path = tmp_dir / f"{uid}_input.{src_ext}"
            src_path.write_bytes(raw_bytes)

            dl_dir = Path(config.get_download_dir())
            base_name = Path(filename).stem
            out_filename = f"{base_name}_converted.{dst_ext}"
            out_path = dl_dir / out_filename
            
            counter = 1
            while out_path.exists():
                out_path = dl_dir / f"{base_name}_converted_{counter}.{dst_ext}"
                counter += 1

            ffmpeg_path = config.get_ffmpeg_path() or "ffmpeg"

            cmd = [ffmpeg_path, "-y", "-i", str(src_path)]

            dst_lower = dst_ext.lower()
            if dst_lower == "mp3":
                cmd += ["-vn", "-acodec", "libmp3lame", "-q:a", "2"]
            elif dst_lower == "aac":
                cmd += ["-vn", "-acodec", "aac", "-b:a", "256k"]
            elif dst_lower == "flac":
                cmd += ["-vn", "-acodec", "flac"]
            elif dst_lower == "wav":
                cmd += ["-vn", "-acodec", "pcm_s16le"]
            elif dst_lower == "ogg":
                cmd += ["-vn", "-acodec", "libvorbis", "-q:a", "5"]
            elif dst_lower == "m4a":
                cmd += ["-vn", "-acodec", "aac", "-b:a", "256k"]
            elif dst_lower == "gif":
                cmd += ["-vf", "fps=15,scale=480:-1:flags=lanczos", "-loop", "0"]
            elif dst_lower in ("jpg", "jpeg", "png", "webp", "bmp"):
                cmd += ["-vf", "scale=iw:ih", "-frames:v", "1"]
            elif dst_lower == "webm":
                cmd += ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-c:a", "libopus"]
            elif dst_lower == "mkv":
                cmd += ["-c:v", "copy", "-c:a", "copy"]
            elif dst_lower == "avi":
                cmd += ["-c:v", "libx264", "-c:a", "mp3"]
            elif dst_lower == "mov":
                cmd += ["-c:v", "libx264", "-c:a", "aac"]
            else:
                cmd += ["-c", "copy"]

            cmd.append(str(out_path))

            logger.info("FFmpeg convert: %s", " ".join(str(c) for c in cmd))
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=600,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            )

            try:
                src_path.unlink(missing_ok=True)
            except Exception:
                pass

            if result.returncode != 0:
                err_out = (result.stderr or result.stdout or "")[-600:]
                logger.error("FFmpeg error: %s", err_out)
                return {"success": False, "error": f"FFmpeg hatası: {err_out}"}

            return {
                "success": True,
                "output_file": str(out_path),
                "output_filename": out_path.name,
            }

        except subprocess.TimeoutExpired:
            return {"success": False, "error": "Dönüştürme zaman aşımına uğradı (>10 dk)"}
        except Exception as exc:
            logger.error("convert_file error: %s", exc, exc_info=True)
            return {"success": False, "error": str(exc)}

    def extract_thumbnail(self, data: str) -> dict[str, Any]:
        """Extract a thumbnail from a partial video file."""
        import base64, json as _json, tempfile, uuid
        try:
            req = _json.loads(data)
            src_ext = req.get("src_ext", "ts").lower()
            data_url = req.get("data_url", "")
            
            if not data_url.startswith("data:"):
                return {"success": False, "error": "Invalid data format"}
                
            header, encoded = data_url.split(",", 1)
            file_data = base64.b64decode(encoded)
            
            tmp_dir = Path(tempfile.gettempdir()) / "suylios_conv"
            tmp_dir.mkdir(exist_ok=True)
            uid = uuid.uuid4().hex[:8]
            
            in_file = tmp_dir / f"thumb_in_{uid}.{src_ext}"
            in_file.write_bytes(file_data)
            
            out_file = tmp_dir / f"thumb_out_{uid}.jpg"
            
            ffmpeg_path = config.get_ffmpeg_path() or "ffmpeg"
            
            cmd = [
                ffmpeg_path,
                "-y",
                "-i", str(in_file),
                "-vframes", "1",
                "-q:v", "2",
                "-vf", "scale=-1:150",
                str(out_file)
            ]
            
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            )
            process.communicate(timeout=10)
            
            try:
                in_file.unlink(missing_ok=True)
            except:
                pass
                
            if out_file.exists():
                img_data = out_file.read_bytes()
                b64 = base64.b64encode(img_data).decode("utf-8")
                out_file.unlink(missing_ok=True)
                return {"success": True, "thumbnail": f"data:image/jpeg;base64,{b64}"}
            else:
                return {"success": False, "error": "No frame extracted"}
        except Exception as e:
            logger.error("extract_thumbnail error: %s", e)
            return {"success": False, "error": str(e)}

    def open_url(self, url: Any) -> dict[str, Any]:
        """Open an external URL in the system's default web browser."""
        try:
            if isinstance(url, dict):
                url = url.get("url", "")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                webbrowser.open(url)
            return {"ok": True}
        except Exception as exc:
            logger.error("open_url failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def get_last_auto_clipboard_url(self) -> str:
        """Return the last URL automatically enqueued by the background clipboard watcher."""
        with self._clipboard_lock:
            return self._last_auto_clipboard_url

    @staticmethod
    def _is_valid_http_url(raw: str) -> bool:
        if not raw or len(raw) > 4096 or any(ch.isspace() for ch in raw):
            return False
        try:
            from urllib.parse import urlparse
            parsed = urlparse(raw)
            return parsed.scheme in ("http", "https") and bool(parsed.netloc)
        except Exception:
            return False

    def _read_system_clipboard(self) -> str:
        """Read the current OS clipboard text directly (works unfocused on Wayland/X11/Win/macOS)."""
        try:
            if sys.platform == "win32":
                import ctypes
                user32 = ctypes.windll.user32  # type: ignore[attr-defined]
                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

                # Fix for 64-bit pointers being truncated to 32-bit integers
                user32.GetClipboardData.restype = ctypes.c_void_p
                kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
                kernel32.GlobalLock.restype = ctypes.c_void_p
                kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

                opened = False
                for _ in range(5):
                    if user32.OpenClipboard(0):
                        opened = True
                        break
                    time.sleep(0.05)
                if not opened:
                    return ""
                try:
                    for fmt in (13, 1):  # CF_UNICODETEXT, CF_TEXT
                        handle = user32.GetClipboardData(fmt)
                        if handle:
                            if fmt == 13:
                                kernel32.GlobalLock.restype = ctypes.c_wchar_p
                                text = kernel32.GlobalLock(handle) or ""
                            else:
                                kernel32.GlobalLock.restype = ctypes.c_char_p
                                raw = kernel32.GlobalLock(handle)
                                text = raw.decode("utf-8", errors="ignore") if raw else ""
                            kernel32.GlobalUnlock(handle)
                            if text:
                                return str(text)
                    return ""
                finally:
                    user32.CloseClipboard()
            elif sys.platform == "darwin":
                result = subprocess.run(
                    ["pbpaste"], capture_output=True, text=True, timeout=2
                )
                return result.stdout if result.returncode == 0 else ""
            else:
                import shutil
                is_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
                # Wayland oturumunda XWayland (GDK_BACKEND=x11) Gtk.Clipboard odak dışı iken
                # güncel panoyu alamaz; bu yüzden Wayland'da önce wl-paste kullanılır.
                if is_wayland:
                    if not hasattr(self, "_wl_paste_bin"):
                        self._wl_paste_bin = shutil.which("wl-paste")
                    if self._wl_paste_bin:
                        try:
                            result = subprocess.run(
                                [self._wl_paste_bin, "--no-newline", "--type", "text/plain"],
                                capture_output=True, text=True, timeout=0.6,
                            )
                            if result.returncode == 0:
                                return result.stdout or ""
                        except Exception:
                            pass

                if not is_wayland and "gi.repository.Gtk" in sys.modules:
                    try:
                        from gi.repository import Gdk, GLib, Gtk  # type: ignore

                        done = threading.Event()
                        holder: dict[str, str] = {"text": ""}

                        def _read_gtk_clip() -> bool:
                            try:
                                cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                                txt = cb.wait_for_text()
                                if txt:
                                    holder["text"] = txt
                            except Exception:
                                pass
                            done.set()
                            return False

                        GLib.idle_add(_read_gtk_clip)
                        if done.wait(0.35):
                            return holder["text"]
                    except Exception:
                        pass

                if not hasattr(self, "_cached_clip_cmd"):
                    candidates = (
                        (["wl-paste", "--no-newline", "--type", "text/plain"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"])
                        if is_wayland
                        else (["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"], ["wl-paste", "--no-newline", "--type", "text/plain"])
                    )
                    self._cached_clip_cmd = next((c for c in candidates if shutil.which(c[0])), None)
                if self._cached_clip_cmd:
                    try:
                        result = subprocess.run(
                            self._cached_clip_cmd, capture_output=True, text=True, timeout=0.6
                        )
                        if result.returncode == 0 and result.stdout:
                            return result.stdout
                    except Exception:
                        pass
                return ""
        except Exception as exc:
            logger.debug("Clipboard read error: %s", exc)
            return ""

    def get_clipboard_text(self) -> str:
        """Read the current clipboard text (uses live Wayland cache when watcher is active)."""
        with self._clipboard_lock:
            if self._wl_watch_active:
                return self._latest_clipboard_text
        text = self._read_system_clipboard()
        with self._clipboard_lock:
            self._latest_clipboard_text = text
        return text

    def _handle_clipboard_text(self, raw_text: str, *, initial: bool = False) -> None:
        """Process a clipboard update and trigger background auto-download immediately when enabled."""
        cleaned = (raw_text or "").strip()
        with self._clipboard_lock:
            self._latest_clipboard_text = raw_text or ""
            if initial:
                self._last_seen_clipboard = cleaned
                return
            if cleaned == self._last_seen_clipboard:
                return
            self._last_seen_clipboard = cleaned

        if not cleaned:
            return
        if not config.get("clipboard_monitor", True) or not config.get("clipboard_auto_download", False):
            return
        if not self._is_valid_http_url(cleaned):
            return

        # Skip if already actively queued/downloading
        try:
            for t in self._dm.get_all_tasks():
                if t.get("url") == cleaned and t.get("status") in ("downloading", "queued", "converting", "merging"):
                    with self._clipboard_lock:
                        self._last_auto_clipboard_url = cleaned
                    return
        except Exception:
            pass

        with self._clipboard_lock:
            self._last_auto_clipboard_url = cleaned

        fmt = str(config.get("default_format", "auto") or "auto")
        qual = str(config.get("default_quality", "best") or "best")
        embed_meta = bool(config.get("embed_metadata", True))
        dl_subs = bool(config.get("download_subtitles", False))
        compress_arch = bool(config.get("auto_compress", False))
        compress_fmt = str(config.get("compress_format", "zip") or "zip")

        res = self.add_download(
            url=cleaned,
            format_type=fmt,
            quality=qual,
            embed_metadata=embed_meta,
            download_subtitles=dl_subs,
            compress_archive=compress_arch,
            compress_format=compress_fmt,
        )
        if not res.get("ok"):
            return

        logger.info("Background auto-download started from clipboard: %s", cleaned)

        def _notify_async() -> None:
            try:
                if self._window:
                    self._window.evaluate_js(
                        f"window._onAutoDownloadAdded && window._onAutoDownloadAdded({json.dumps(cleaned)})"
                    )
            except Exception:
                pass
            try:
                lang = str(config.get("language", "tr") or "tr")
                short_url = cleaned if len(cleaned) <= 72 else cleaned[:69] + "..."
                msg = (
                    f"Auto-download started: {short_url}"
                    if lang == "en"
                    else f"Anında indirme başlatıldı: {short_url}"
                )
                self.show_desktop_notification("Suylios Downloader", msg)
            except Exception:
                pass

        threading.Thread(target=_notify_async, daemon=True, name="clip-notify").start()

    def pick_folder(self) -> str:
        """Open a native folder-picker dialog and return the chosen path."""
        try:
            if self._window:
                result = self._window.create_file_dialog(
                    webview.FOLDER_DIALOG,
                )
                if result and len(result) > 0:
                    return result[0]
        except Exception as exc:
            logger.error("pick_folder failed: %s", exc)
        return ""

    def pick_file(self, file_types: Any = ("Text Dosyaları (*.txt)", "Tüm Dosyalar (*.*)")) -> str:
        """Open a native file-picker dialog and return the chosen path."""
        try:
            if self._window:
                if isinstance(file_types, list):
                    file_types = tuple(f if isinstance(f, str) else f"{f[0]}" for f in file_types)
                result = self._window.create_file_dialog(
                    webview.OPEN_DIALOG,
                    file_types=file_types,
                )
                if result and len(result) > 0:
                    return result[0]
        except Exception as exc:
            logger.error("pick_file failed: %s", exc)
        return ""

    # ------------------------------------------------------------------
    # Window controls
    # ------------------------------------------------------------------

    def minimize_window(self) -> None:
        if self._window:
            self._window.minimize()

    def _get_work_area(self) -> tuple[int, int, int, int]:
        """Get monitor working area excluding taskbar."""
        if sys.platform != "win32":
            # Linux: Qt ekranından gerçek çözünürlüğü al
            try:
                from PyQt5.QtWidgets import QApplication  # type: ignore
                app = QApplication.instance()
                if app:
                    screen = app.primaryScreen()
                    if screen:
                        geom = screen.availableGeometry()
                        return geom.x(), geom.y(), geom.width(), geom.height()
            except Exception:
                pass
            try:
                from PyQt6.QtWidgets import QApplication  # type: ignore
                app = QApplication.instance()
                if app:
                    screen = app.primaryScreen()
                    if screen:
                        geom = screen.availableGeometry()
                        return geom.x(), geom.y(), geom.width(), geom.height()
            except Exception:
                pass
            # GTK / GDK ekranından çalışma alanını süreç içi oku
            if "gi.repository.Gdk" in sys.modules:
                try:
                    from gi.repository import Gdk, GLib  # type: ignore

                    done = threading.Event()
                    area: list[tuple[int, int, int, int]] = []

                    def _read_gdk_area() -> bool:
                        try:
                            disp = Gdk.Display.get_default()
                            mon = disp.get_primary_monitor() if disp else None
                            if mon is None and disp and disp.get_n_monitors() > 0:
                                mon = disp.get_monitor(0)
                            if mon is not None:
                                wa = mon.get_workarea()
                                area.append((wa.x, wa.y, wa.width, wa.height))
                        except Exception:
                            pass
                        done.set()
                        return False

                    GLib.idle_add(_read_gdk_area)
                    if done.wait(0.35) and area:
                        return area[0]
                except Exception:
                    pass
            # xrandr fallback
            try:
                import subprocess, re
                out = subprocess.check_output(["xrandr", "--current"], timeout=2).decode()
                for line in out.splitlines():
                    if " connected" in line:
                        m = re.search(r"(\d+)x(\d+)\+(\d+)\+(\d+)", line)
                        if m:
                            return int(m.group(3)), int(m.group(4)), int(m.group(1)), int(m.group(2))
            except Exception:
                pass
            return 0, 0, 1920, 1080
        try:
            import ctypes
            user32 = ctypes.windll.user32  # type: ignore
            hwnd = user32.GetForegroundWindow()
            hmonitor = user32.MonitorFromWindow(hwnd, 2)

            class RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long),
                ]

            class MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_ulong), ("rcMonitor", RECT),
                    ("rcWork", RECT), ("dwFlags", ctypes.c_ulong),
                ]

            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
                w = mi.rcWork.right - mi.rcWork.left
                h = mi.rcWork.bottom - mi.rcWork.top
                return mi.rcWork.left, mi.rcWork.top, w, h
        except Exception as exc:
            logger.error("_get_work_area error: %s", exc)
        return 0, 0, 1920, 1040

    def maximize_window(self) -> None:
        """Toggle maximise to monitor work area without hiding taskbar."""
        if not self._window:
            return
        is_max = getattr(self, "_is_maximized", False)
        try:
            if is_max:
                saved = getattr(self, "_normal_geom", (100, 100, 1100, 700))
                self._window.move(saved[0], saved[1])
                self._window.resize(saved[2], saved[3])
                self._is_maximized = False
            else:
                self._normal_geom = (
                    getattr(self._window, "x", 100),
                    getattr(self._window, "y", 100),
                    getattr(self._window, "width", 1100),
                    getattr(self._window, "height", 700),
                )
                x, y, w, h = self._get_work_area()
                self._window.move(x, y)
                self._window.resize(w, h)
                self._is_maximized = True
        except Exception as exc:
            logger.error("maximize_window failed: %s", exc)

    def close_window(self) -> dict[str, Any]:
        """Intercept window close request from UI."""
        background_mode = config.get("background_mode", False)
        active = self._dm.get_active_count()
        scheduled = sum(1 for t in self._dm.get_all_tasks() if t.get("scheduled_at", 0) > 0)

        if background_mode or active > 0 or scheduled > 0:
            self.hide_to_tray()
            if getattr(self, "_first_tray_notify", True):
                self._first_tray_notify = False
                if hasattr(self, "_tray_icon") and self._tray_icon:
                    try:
                        self._tray_icon.notify(
                            "Suylios Downloader arka planda çalışmaya devam ediyor. Açmak veya kapatmak için gizli simgelere göz atın.",
                            "Uygulama Arka Plana Taşındı"
                        )
                    except Exception as e:
                        logger.warning("Tray notify failed: %s", e)
            return {"action": "hidden"}

        self.force_quit()
        return {"action": "closed"}


    # ------------------------------------------------------------------
    # App info
    # ------------------------------------------------------------------

    def get_app_info(self) -> dict[str, str]:
        return {
            "name": APP_NAME,
            "version": APP_VERSION,
            "github_url": APP_GITHUB,
        }

    def get_supported_sites(self) -> list[dict[str, Any]]:
        """Return full list of supported sites from SiteRegistry (SUPPORTED_SITES.json + live delta)."""
        try:
            from src.engine.site_registry import site_registry
            merged = site_registry.get_supported_sites()
            if merged:
                return merged
        except Exception as exc:
            logger.debug("SiteRegistry get_supported_sites fallback: %s", exc)
        try:
            candidates = [
                Path(__file__).resolve().parent.parent / "hotfixes" / "SUPPORTED_SITES.json",
                Path(_resolve_ui_path()).parent.parent.parent / "hotfixes" / "SUPPORTED_SITES.json",
                Path(_resolve_ui_path()).parent / "SUPPORTED_SITES.json",
                Path(_resolve_ui_path()).parent.parent / "SUPPORTED_SITES.json",
                Path(_resolve_ui_path()).parent.parent.parent / "SUPPORTED_SITES.json",
                Path(__file__).resolve().parent.parent / "SUPPORTED_SITES.json",
                Path(sys.executable).parent / "hotfixes" / "SUPPORTED_SITES.json",
                Path(sys.executable).parent / "SUPPORTED_SITES.json",
                Path(sys.executable).parent / "_internal" / "SUPPORTED_SITES.json",
            ]
            if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
                candidates.insert(0, Path(sys._MEIPASS) / "hotfixes" / "SUPPORTED_SITES.json")
                candidates.insert(0, Path(sys._MEIPASS) / "SUPPORTED_SITES.json")
                candidates.insert(0, Path(sys._MEIPASS).parent / "SUPPORTED_SITES.json")

            for json_path in candidates:
                if json_path.exists():
                    with open(json_path, "r", encoding="utf-8") as f:
                        return json.load(f)
        except Exception as exc:
            logger.error("Failed to load SUPPORTED_SITES.json: %s", exc)
        return []

    # ------------------------------------------------------------------
    # Localization / Locales
    # ------------------------------------------------------------------

    def get_available_locales(self) -> list[dict[str, str]]:
        """Return list of available localization languages."""
        locales = [{"code": "tr", "name": "Türkçe"}, {"code": "en", "name": "English"}]
        try:
            ui_dir = Path(_resolve_ui_path()).parent
            loc_dir = ui_dir / "locales"
            if loc_dir.exists():
                for sub in loc_dir.iterdir():
                    if sub.is_dir() and sub.name not in ["tr", "en"]:
                        json_file = sub / f"{sub.name}.json"
                        if json_file.exists():
                            locales.append({"code": sub.name, "name": sub.name.upper()})
        except Exception as exc:
            logger.error("Error scanning locales: %s", exc)
        return locales

    def get_locale(self, lang: str) -> dict[str, str]:
        """Load and return translation dictionary for the requested language code."""
        try:
            ui_dir = Path(_resolve_ui_path()).parent
            for p in [ui_dir / "locales" / lang / f"{lang}.json", ui_dir / "locales" / f"{lang}.json"]:
                if p.exists():
                    with open(p, "r", encoding="utf-8") as fh:
                        return json.load(fh)
        except Exception as exc:
            logger.error("Error loading locale %s: %s", lang, exc)
        return {}

    # ------------------------------------------------------------------
    # v1.2.0 – Batch, Scheduled, Auto-shutdown, Media Preview, Tray
    # ------------------------------------------------------------------

    def add_batch_downloads(
        self, urls_text: str, format_type: str = "auto", quality: str = "best",
        embed_metadata: bool = True, download_subtitles: bool = False,
        compress_archive: bool = False, compress_format: str = "zip",
    ) -> dict[str, Any]:
        """Parse a newline-separated list of URLs and enqueue all."""
        try:
            urls = [u.strip() for u in urls_text.splitlines() if u.strip()]
            if not urls:
                return {"ok": False, "error": "No valid URLs provided."}
            tasks = self._dm.add_batch_tasks(
                urls=urls, format_type=format_type, quality=quality,
                embed_metadata=embed_metadata, download_subtitles=download_subtitles,
                compress_archive=compress_archive, compress_format=compress_format,
            )
            return {"ok": True, "count": len(tasks), "tasks": [t.to_dict() for t in tasks]}
        except Exception as exc:
            logger.error("add_batch_downloads failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def schedule_download(
        self, url: str, format_type: str = "auto", quality: str = "best",
        scheduled_at: int = 0, start_time: str = "", end_time: str = "",
    ) -> dict[str, Any]:
        """Enqueue a download to start at a specific Unix timestamp."""
        try:
            task = self._dm.add_task(
                url=url, format_type=format_type, quality=quality,
                scheduled_at=scheduled_at, start_time=start_time, end_time=end_time,
            )
            return {"ok": True, "task": task.to_dict()}
        except Exception as exc:
            logger.error("schedule_download failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def set_auto_shutdown(self, mode: str) -> dict[str, Any]:
        """Set auto-shutdown mode. mode: '' | 'shutdown' | 'sleep'"""
        self._auto_shutdown_mode = mode
        logger.info("Auto-shutdown mode set to: %s", mode)
        return {"ok": True, "mode": mode}

    def get_auto_shutdown(self) -> dict[str, Any]:
        return {"mode": self._auto_shutdown_mode}

    def has_active_downloads(self) -> dict[str, Any]:
        """Return whether any downloads are actively running or scheduled."""
        active = self._dm.get_active_count()
        scheduled = sum(
            1 for t in self._dm.get_all_tasks()
            if t.get("scheduled_at", 0) > 0
        )
        return {"active": active, "scheduled": scheduled, "any": (active + scheduled) > 0}

    def get_file_for_preview(self, task_id: str) -> dict[str, Any]:
        """Return file path info and playlist array for the built-in media player preview."""
        try:
            hist = config.get_history()
            item = next((h for h in hist if h.get("id") == task_id), None)
            if not item:
                task_dict = self._dm.get_task(task_id)
                item = task_dict
            if not item:
                return {"ok": False, "error": "Not found"}
            filepath = item.get("filename", "")
            if not filepath or not Path(filepath).exists():
                return {"ok": False, "error": "File not found on disk."}
            
            filepath_path = Path(filepath)
            folder = filepath_path if filepath_path.is_dir() else filepath_path.parent
            
            video_exts = {"mp4", "mkv", "webm", "mov", "avi"}
            audio_exts = {"mp3", "flac", "m4a", "wav", "ogg", "aac"}
            image_exts = {"jpg", "jpeg", "png", "gif", "webp", "bmp"}
            all_exts = video_exts | audio_exts | image_exts

            playlist = []
            current_index = 0
            
            if folder.exists() and folder.is_dir():
                try:
                    files = sorted([f for f in folder.iterdir() if f.is_file() and f.suffix.lower().lstrip(".") in all_exts], key=lambda x: x.name.lower())
                    for idx, f in enumerate(files):
                        f_ext = f.suffix.lower().lstrip(".")
                        f_type = "video" if f_ext in video_exts else ("audio" if f_ext in audio_exts else "image")
                        playlist.append({
                            "title": f.name,
                            "url": "file:///" + str(f.resolve()).replace("\\", "/"),
                            "type": f_type,
                            "filepath": str(f.resolve())
                        })
                        if not filepath_path.is_dir() and f.resolve() == filepath_path.resolve():
                            current_index = idx
                except Exception:
                    pass

            if not playlist and not filepath_path.is_dir() and filepath_path.exists():
                ext = filepath_path.suffix.lower().lstrip(".")
                media_type = "video" if ext in video_exts else ("audio" if ext in audio_exts else ("image" if ext in image_exts else "unknown"))
                playlist.append({
                    "title": item.get("title") or filepath_path.name,
                    "url": "file:///" + str(filepath_path.resolve()).replace("\\", "/"),
                    "type": media_type,
                    "filepath": str(filepath_path.resolve())
                })
                current_index = 0

            if not playlist:
                return {"ok": False, "error": "Klasörde oynatılabilir medya (video, ses veya görsel) bulunamadı."}

            current_item = playlist[current_index] if current_index < len(playlist) else playlist[0]

            return {
                "ok": True,
                "url": current_item["url"],
                "type": current_item["type"],
                "title": current_item["title"],
                "playlist": playlist,
                "current_index": current_index,
                "folder_path": str(folder.resolve()),
                "total_items": len(playlist)
            }
        except Exception as exc:
            logger.error("get_file_for_preview failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def hide_to_tray(self) -> None:
        """Hide the main window to the system tray."""
        if self._window:
            try:
                self._window.hide()
            except Exception as exc:
                logger.error("hide_to_tray failed: %s", exc)

    def show_from_tray(self) -> None:
        """Restore the main window from the system tray."""
        if self._window:
            try:
                self._window.show()
                self._window.restore()
            except Exception as exc:
                logger.error("show_from_tray failed: %s", exc)
        if os.name == "nt":
            try:
                import ctypes
                hwnd = ctypes.windll.user32.FindWindowW(None, APP_NAME)
                if hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 9)
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

    def force_quit(self) -> None:
        """Force a complete application exit."""
        self._force_quit = True
        try:
            self._dm.shutdown()
            config.save()
            if self._tray_icon:
                self._tray_icon.stop()
        except Exception:
            pass
        if self._window:
            self._window.destroy()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def run_system_command(self, command: str) -> dict[str, Any]:
        """Execute a system-level power command: shutdown_init, shutdown_abort, sleep."""
        try:
            cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if command == "shutdown_init":
                if os.name == "nt":
                    subprocess.Popen(
                        ["shutdown", "/s", "/t", "60", "/c", "Suylios Downloader: downloads complete."],
                        creationflags=cflags,
                    )
                else:
                    subprocess.Popen(["shutdown", "+1", "Suylios Downloader: downloads complete."])
                logger.info("System shutdown scheduled in 60 seconds.")
                return {"ok": True}
            elif command == "shutdown_abort":
                if os.name == "nt":
                    subprocess.Popen(["shutdown", "/a"], creationflags=cflags)
                else:
                    subprocess.Popen(["shutdown", "-c"])
                logger.info("System shutdown aborted.")
                return {"ok": True}
            elif command == "sleep":
                if os.name == "nt":
                    subprocess.Popen(
                        ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                        creationflags=cflags,
                    )
                else:
                    subprocess.Popen(["systemctl", "suspend"])
                logger.info("System sleep triggered.")
                return {"ok": True}
            else:
                return {"ok": False, "error": f"Unknown command: {command}"}
        except Exception as exc:
            logger.error("run_system_command failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def check_for_updates(self) -> dict[str, Any]:
        """Check latest release on GitHub API (with true SemVer) and sync Channel 2 hotfixes."""
        try:
            from src.engine.site_registry import parse_semver
            from src.engine.smart_updater import smart_updater
            # Arka planda Kanal 2 (Zero-Release Hotfix) beslemesini sessizce senkronize et
            threading.Thread(target=smart_updater.sync_hotfix_channel, daemon=True).start()
        except Exception:
            def parse_semver(v: str) -> tuple[int, int, int, int]:
                parts = [int(x) if x.isdigit() else 0 for x in v.strip().lstrip("vV").split(".")[:4]]
                return (parts + [0, 0, 0, 0])[:4]  # type: ignore[return-value]

        try:
            import urllib.request
            req = urllib.request.Request(
                f"https://api.github.com/repos/sayrias/suylios-downloader/releases/latest?t={int(time.time())}",
                headers={"User-Agent": "SuyliosDownloader"}
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                tag = data.get("tag_name", "").lstrip("vV")
                current = APP_VERSION.lstrip("vV")
                download_url = ""
                for asset in data.get("assets", []):
                    name = asset.get("name", "")
                    if sys.platform.startswith("linux") and (name.endswith(".AppImage") or "Linux" in name):
                        download_url = asset.get("browser_download_url", "")
                        break
                    if name.endswith(".zip") and "Portable" in name:
                        download_url = asset.get("browser_download_url", "")
                        break
                
                if not download_url:
                    for asset in data.get("assets", []):
                        if asset.get("name", "").endswith(".exe"):
                            download_url = asset.get("browser_download_url", "")
                            break
                return {
                    "ok": True,
                    "has_update": bool(tag) and parse_semver(tag) > parse_semver(current),
                    "latest_version": tag,
                    "download_url": download_url or data.get("html_url", ""),
                    "release_notes": data.get("body", "")
                }
        except Exception as exc:
            logger.warning("Update check error: %s", exc)
            return {"ok": False, "error": str(exc)}

    def get_update_center_status(self) -> dict[str, Any]:
        """Return 3-Channel Smart Updater status (App Core, Hotfix Manifest, PyPI Engines, Rust Engine)."""
        try:
            from src.engine.smart_updater import smart_updater
            return smart_updater.get_update_center_status(APP_VERSION)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def sync_hotfix_updates(self) -> dict[str, Any]:
        """Channel 2: Sync Zero-Release Ed25519 Hotfix Feed immediately without restarting."""
        try:
            from src.engine.smart_updater import smart_updater
            return smart_updater.sync_hotfix_channel()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def check_all_updates(self) -> dict[str, Any]:
        """Check all 3 channels (App Release + Ed25519 Hotfix Feed + PyPI Engine Wheels)."""
        try:
            from src.engine.smart_updater import smart_updater
            return smart_updater.check_all_channels(APP_VERSION)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def update_pypi_engines(self, packages: Any = None) -> dict[str, Any]:
        """Channel 3: Update yt-dlp / gallery-dl / cyberdrop-dl / async-mega-py via atomic wheel overlay."""
        try:
            from src.engine.smart_updater import smart_updater
            pkg_list = packages if isinstance(packages, list) else None
            return smart_updater.update_pypi_engines(pkg_list)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def rollback_pypi_engines(self) -> dict[str, Any]:
        """Roll back Channel 3 Python wheel overlay to the previous working snapshot."""
        try:
            from src.engine.smart_updater import smart_updater
            return smart_updater.rollback_engines()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def perform_update(self, download_url: str) -> dict[str, Any]:
        """Download portable zip asynchronously and perform in-place update."""
        if not download_url or not download_url.endswith(".zip"):
            webbrowser.open(download_url or APP_GITHUB)
            return {"ok": True, "browser": True}
        
        def _update_thread():
            try:
                import urllib.request
                import zipfile
                import shutil
                
                def _send_progress(progress, status, downloaded=0, total=0, error=""):
                    """Send progress event to UI."""
                    try:
                        if self._window:
                            js = (
                                f"window.dispatchEvent(new CustomEvent('updateProgress', "
                                f"{{detail: {{progress: {progress}, downloaded: {downloaded}, "
                                f"total: {total}, status: '{status}', error: '{error}'}}}}))"
                            )
                            self._window.evaluate_js(js)
                    except Exception:
                        pass
                
                _send_progress(0, "downloading")
                
                appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
                upd_dir = Path(appdata) / "SuyliosDownloader" / "UpdateTemp"
                if upd_dir.exists():
                    shutil.rmtree(upd_dir, ignore_errors=True)
                upd_dir.mkdir(parents=True, exist_ok=True)
                
                zip_path = upd_dir / "update.zip"
                
                # Download with progress
                req = urllib.request.Request(download_url, headers={"User-Agent": "SuyliosDownloader"})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    total_size = int(resp.headers.get("Content-Length", 0))
                    downloaded = 0
                    last_report = 0
                    
                    with open(zip_path, "wb") as f:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
                            downloaded += len(chunk)
                            percent = min(99, int((downloaded / total_size) * 100)) if total_size > 0 else 0
                            
                            # Report every 2% to avoid flooding
                            if percent >= last_report + 2 or percent >= 99:
                                _send_progress(percent, "downloading", downloaded, total_size)
                                last_report = percent

                _send_progress(100, "extracting")
                time.sleep(0.5)  # Give UI time to render

                # Extract zip
                with zipfile.ZipFile(zip_path, 'r') as zf:
                    zf.extractall(upd_dir)
                    
                zip_path.unlink(missing_ok=True)
                
                current_exe = sys.executable if getattr(sys, "frozen", False) else ""
                if not current_exe or not current_exe.endswith(".exe") or sys.platform != "win32":
                    _send_progress(100, "done")
                    if sys.platform == "win32" and hasattr(os, "startfile"):
                        os.startfile(str(upd_dir))  # type: ignore
                    return

                app_dir = Path(current_exe).parent
                current_exe_name = Path(current_exe).name
                current_pid = os.getpid()
                
                portable_folder = upd_dir / "Suylios-Portable"
                if not portable_folder.exists():
                    # Try to find the first subfolder that contains an exe
                    for item in upd_dir.iterdir():
                        if item.is_dir() and any(item.glob("*.exe")):
                            portable_folder = item
                            break
                    else:
                        portable_folder = upd_dir
                
                _send_progress(100, "installing")
                time.sleep(0.3)
                
                # Create a robust updater bat script
                launcher_dir = Path(appdata) / "SuyliosDownloader"
                bat_path = launcher_dir / "update_launcher.bat"
                
                bat_content = f'''@echo off
chcp 65001 >nul 2>&1
title Suylios Downloader - Guncelleniyor...

:: Kill the running process by PID first, then by name as fallback
taskkill /PID {current_pid} /F >nul 2>&1
timeout /t 2 /nobreak >nul
taskkill /IM "{current_exe_name}" /F >nul 2>&1
timeout /t 2 /nobreak >nul

:: Copy files non-interactively using PowerShell first, then xcopy with <nul redirection so it NEVER hangs!
powershell -NoProfile -ExecutionPolicy Bypass -Command "Copy-Item -Path '{portable_folder}\\*' -Destination '{app_dir}' -Recurse -Force -ErrorAction SilentlyContinue" >nul 2>&1
xcopy /y /e /h /c /i /r "{portable_folder}\\*" "{app_dir}\\." <nul >nul 2>&1

:: If portable package has suylios.exe but current executable is different (e.g. Suylios.exe or SuyliosDownloader.exe), sync them!
if exist "{portable_folder}\\suylios.exe" (
    if /I not "{current_exe_name}"=="suylios.exe" (
        copy /y "{portable_folder}\\suylios.exe" "{app_dir}\\{current_exe_name}" <nul >nul 2>&1
    )
)

timeout /t 1 /nobreak >nul

if exist "{app_dir}\\{current_exe_name}" (
    start "" "{app_dir}\\{current_exe_name}"
) else if exist "{app_dir}\\suylios.exe" (
    start "" "{app_dir}\\suylios.exe"
) else if exist "{app_dir}\\Suylios.exe" (
    start "" "{app_dir}\\Suylios.exe"
) else if exist "{app_dir}\\SuyliosDownloader.exe" (
    start "" "{app_dir}\\SuyliosDownloader.exe"
)

:: Clean up update folder and vbs/bat files
rmdir /s /q "{upd_dir}" >nul 2>&1
del "{launcher_dir / 'update_launcher.vbs'}" >nul 2>&1
del "%~f0" >nul 2>&1
'''
                with open(bat_path, "w", encoding="utf-8") as bf:
                    bf.write(bat_content)

                vbs_path = launcher_dir / "update_launcher.vbs"
                vbs_content = f'CreateObject("Wscript.Shell").Run chr(34) & "{bat_path}" & chr(34), 0, False\n'
                with open(vbs_path, "w", encoding="utf-8") as vf:
                    vf.write(vbs_content)

                logger.info("Update bat written to %s and vbs to %s", bat_path, vbs_path)
                logger.info("Portable folder: %s", portable_folder)
                logger.info("App dir: %s", app_dir)
                
                # Launch the updater via hidden VBScript (0 = hidden, no console window at all)
                if "Program Files" in str(app_dir) or not os.access(str(app_dir), os.W_OK):
                    try:
                        import ctypes
                        ctypes.windll.shell32.ShellExecuteW(None, "runas", "wscript.exe", f'"{vbs_path}"', str(launcher_dir), 0)
                    except Exception:
                        subprocess.Popen(["wscript.exe", str(vbs_path)], shell=False, creationflags=0x08000000, cwd=str(launcher_dir))
                else:
                    subprocess.Popen(["wscript.exe", str(vbs_path)], shell=False, creationflags=0x08000000, cwd=str(launcher_dir))
                
                time.sleep(1)
                self.force_quit()

            except Exception as exc:
                logger.error("Update failed: %s", exc)
                _send_progress(0, "error", error=str(exc).replace("'", "\\'"))

        threading.Thread(target=_update_thread, daemon=True).start()
        return {"ok": True, "async": True}

    def shutdown(self) -> None:
        """Called on window close to release resources."""
        if getattr(self, "_is_shutdown", False):
            return
        self._is_shutdown = True
        try:
            from src.engine.dns_proxy import dns_proxy
            dns_proxy.stop()
        except Exception:
            pass
        try:
            proc = getattr(self, "_wl_watch_proc", None)
            if proc is not None:
                self._wl_watch_active = False
                self._wl_watch_proc = None
                try:
                    proc.terminate()
                except Exception:
                    pass
            if hasattr(self, "_tray_icon") and self._tray_icon:
                try:
                    self._tray_icon.visible = False
                    self._tray_icon.stop()
                except Exception:
                    pass
            if hasattr(self, "_single_instance_socket") and self._single_instance_socket:
                try:
                    self._single_instance_socket.close()
                except Exception:
                    pass
            self._dm.shutdown()
            config.save()
        except Exception as exc:
            logger.error("Shutdown error: %s", exc)


def _create_tray_icon(bridge) -> None:
    """Initialize and run pystray system tray icon in background thread."""
    try:
        import pystray
        from PIL import Image, ImageDraw

        # Load or create tray icon
        icon_path = Path(_resolve_ui_path()).parent / "icon.ico"
        if icon_path.exists():
            try:
                img = Image.open(str(icon_path)).convert("RGBA").resize((32, 32))
            except Exception:
                img = None
        else:
            img = None

        if img is None:
            # Generate a simple purple-cyan "S" icon
            img = Image.new("RGBA", (32, 32), (18, 18, 28, 255))
            draw = ImageDraw.Draw(img)
            draw.ellipse([2, 2, 30, 30], outline=(0, 240, 255), width=2)
            draw.text((9, 6), "S", fill=(168, 85, 247))

        def _show_window(icon, item):
            if bridge._window:
                bridge._window.show()
                bridge._window.restore()

        def _quit_app(icon, item):
            bridge.force_quit()
            icon.stop()

        def _get_open_label(item):
            return "Suylios'u Aç" if config.get("language", "tr") == "tr" else "Open Suylios"

        def _get_exit_label(item):
            return "Çıkış" if config.get("language", "tr") == "tr" else "Exit"

        menu = pystray.Menu(
            pystray.MenuItem(_get_open_label, _show_window, default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(_get_exit_label, _quit_app),
        )

        tray = pystray.Icon("suylios", img, f"{APP_NAME}", menu)
        bridge._tray_icon = tray
        logger.info("System tray icon started.")
        tray.run()
    except Exception as exc:
        logger.warning("System tray not available: %s", exc)


def _scheduler_and_shutdown_loop(bridge) -> None:
    """Background daemon loop: checks scheduled tasks and auto-shutdown trigger."""
    import time
    while not bridge._force_quit:
        try:
            bridge._dm.check_scheduled_tasks()

            # Auto-shutdown check: if mode is set and no active downloads
            if bridge._auto_shutdown_mode:
                active = bridge._dm.get_active_count()
                if active == 0:
                    mode = bridge._auto_shutdown_mode
                    bridge._auto_shutdown_mode = ""
                    logger.info("Auto-shutdown triggered: %s", mode)
                    try:
                        if bridge._window:
                            bridge._window.evaluate_js(
                                f"window._triggerAutoShutdown && window._triggerAutoShutdown('{mode}')"
                            )
                    except Exception:
                        pass
                    # Actual OS command executed from JS after user confirmation countdown
        except Exception as exc:
            logger.warning("Scheduler loop error: %s", exc)
        time.sleep(5)


def _clipboard_watcher_loop(bridge: Bridge) -> None:
    """Background daemon loop that reacts immediately to clipboard URLs even when hidden/unfocused."""
    import shutil

    def _stopped() -> bool:
        return bool(bridge._force_quit or getattr(bridge, "_is_shutdown", False))

    # Linux Wayland: event-driven wl-paste --watch (0% idle CPU, works without XWayland focus)
    if sys.platform.startswith("linux") and os.environ.get("WAYLAND_DISPLAY"):
        wl_paste = shutil.which("wl-paste")
        if wl_paste:
            failures = 0
            seeded = False
            while not _stopped() and failures < 3:
                proc = None
                try:
                    proc = subprocess.Popen(
                        [wl_paste, "--type", "text/plain", "--watch", "sh", "-c", 'cat; printf "\\000"'],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                    )
                    with bridge._clipboard_lock:
                        bridge._wl_watch_proc = proc
                        bridge._wl_watch_active = True

                    fd = proc.stdout.fileno() if proc.stdout else -1
                    buf = bytearray()
                    MAX_ENTRY = 16384
                    while fd >= 0 and not _stopped():
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            break
                        start = 0
                        while True:
                            nul_idx = chunk.find(b"\x00", start)
                            if nul_idx == -1:
                                rem = chunk[start:]
                                if len(buf) < MAX_ENTRY:
                                    buf.extend(rem[: MAX_ENTRY - len(buf)])
                                break
                            seg = chunk[start:nul_idx]
                            if len(buf) < MAX_ENTRY:
                                buf.extend(seg[: MAX_ENTRY - len(buf)])
                            text = buf.decode("utf-8", errors="replace")
                            buf.clear()
                            is_initial = not seeded
                            seeded = True
                            bridge._handle_clipboard_text(text, initial=is_initial)
                            start = nul_idx + 1
                    failures += 1
                except Exception as exc:
                    failures += 1
                    logger.debug("Wayland clipboard watcher error: %s", exc)
                finally:
                    with bridge._clipboard_lock:
                        bridge._wl_watch_active = False
                        if bridge._wl_watch_proc is proc:
                            bridge._wl_watch_proc = None
                    if proc is not None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=1)
                        except Exception:
                            pass
                if not _stopped() and failures < 3:
                    time.sleep(1.0)
            if _stopped():
                return

    # Cross-platform fallback (Windows, macOS, Linux X11, or Wayland without wl-paste)
    try:
        initial_text = bridge._read_system_clipboard()
        bridge._handle_clipboard_text(initial_text, initial=True)
    except Exception:
        pass

    while not _stopped():
        try:
            if config.get("clipboard_monitor", True) and config.get("clipboard_auto_download", False):
                txt = bridge._read_system_clipboard()
                bridge._handle_clipboard_text(txt, initial=False)
        except Exception as exc:
            logger.debug("Clipboard watcher poll error: %s", exc)
        time.sleep(0.85)


def _ensure_single_instance(bridge_holder: Optional[Any] = None) -> None:
    import socket
    if bridge_holder is None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(("127.0.0.1", SINGLE_INSTANCE_PORT))
            s.sendall(b"RESTORE\n")
            s.close()
            print("⚡ Suylios zaten arka planda çalışıyor! Mevcut pencere öne getiriliyor...")
            sys.exit(0)
        except (ConnectionRefusedError, OSError):
            pass
    else:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
            server.listen(5)
            if bridge_holder is not None:
                bridge_holder._single_instance_socket = server
        except Exception as exc:
            logger.warning("Single instance bind error: %s", exc)
            return

        def listener():
            while True:
                try:
                    conn, _ = server.accept()
                    data = conn.recv(1024)
                    conn.close()
                    if b"RESTORE" in data:
                        win_obj = getattr(bridge_holder, "_window", None) or getattr(bridge_holder, "window", None)
                        if win_obj:
                            try:
                                win_obj.show()
                                win_obj.restore()
                            except Exception:
                                pass
                        if hasattr(bridge_holder, "show_from_tray"):
                            try:
                                bridge_holder.show_from_tray()
                            except Exception:
                                pass
                        if os.name == "nt":
                            try:
                                import ctypes
                                hwnd = ctypes.windll.user32.FindWindowW(None, APP_NAME)
                                if hwnd:
                                    SW_RESTORE = 9
                                    ctypes.windll.user32.ShowWindow(hwnd, SW_RESTORE)
                                    ctypes.windll.user32.SetForegroundWindow(hwnd)
                            except Exception:
                                pass
                except Exception:
                    break

        t = threading.Thread(target=listener, daemon=True, name="single_instance")
        t.start()


def _ensure_pywebview_webchannel() -> None:
    """Ensure pywebview on Linux QtWebEngine can load qwebchannel.js and robustly connect QWebChannel over IPC."""
    if sys.platform != "linux":
        return
    try:
        import webview.platforms.qt as qt_platform
        import webview.util as wv_util

        old_load_js_files = getattr(wv_util, "load_js_files", None)
        if old_load_js_files and not getattr(old_load_js_files, "_is_patched", False):
            def patched_load_js_files(window, platform):
                js_code, finish_script = old_load_js_files(window, platform)
                if platform == "qtwebengine":
                    robust_finish = (
                        "window.pywebview._createApi(JSON.parse('%(functions)s'));\n"
                        "if (window.pywebview.platform == 'qtwebengine') {\n"
                        "  var _connectWebChannel = function() {\n"
                        "    if (typeof QWebChannel !== 'undefined' && typeof qt !== 'undefined' && qt.webChannelTransport) {\n"
                        "      new QWebChannel(qt.webChannelTransport, function(channel) {\n"
                        "          window.pywebview._QWebChannel = channel;\n"
                        "          window.dispatchEvent(new CustomEvent('pywebviewready'));\n"
                        "      });\n"
                        "    } else {\n"
                        "      setTimeout(_connectWebChannel, 20);\n"
                        "    }\n"
                        "  };\n"
                        "  _connectWebChannel();\n"
                        "} else {\n"
                        "  window.dispatchEvent(new CustomEvent('pywebviewready'));\n"
                        "}\n"
                    )
                    finish_script = robust_finish
                    fragile_api = "if (!window.pywebview._QWebChannel) {\n          setTimeout(function () {\n            window.pywebview._QWebChannel.objects.external.call("
                    if fragile_api in js_code:
                        js_code = js_code.replace(
                            fragile_api,
                            "var _callWebEngine = function() { if (window.pywebview._QWebChannel && window.pywebview._QWebChannel.objects && window.pywebview._QWebChannel.objects.external) { window.pywebview._QWebChannel.objects.external.call("
                        )
                        js_code = js_code.replace("}, 100);\n        } else {\n          window.pywebview._QWebChannel.objects.external.call(\n            funcName,\n            pywebview.stringify(params),\n            id\n          );\n        }", "} else { setTimeout(_callWebEngine, 30); } }; _callWebEngine();")
                return js_code, finish_script
            patched_load_js_files._is_patched = True
            wv_util.load_js_files = patched_load_js_files

        old_set_js_api = getattr(qt_platform.BrowserView, "_set_js_api", None)
        if not old_set_js_api:
            return

        def patched_set_js_api(self):
            try:
                from PyQt6 import QtCore
                is_webengine = getattr(qt_platform, "is_webengine", True)
                if is_webengine:
                    source = None
                    qwebchannel_js = QtCore.QFile('://qtwebchannel/qwebchannel.js')
                    if qwebchannel_js.open(QtCore.QFile.OpenModeFlag.ReadOnly if hasattr(QtCore.QFile, "OpenModeFlag") else QtCore.QFile.ReadOnly): # type: ignore
                        source = bytes(qwebchannel_js.readAll()).decode('utf-8')
                        qwebchannel_js.close()
                    if not source:
                        for path in ('/usr/share/qt6/webchannel/qwebchannel.js', '/usr/share/qt/webchannel/qwebchannel.js', '/usr/share/qt5/webchannel/qwebchannel.js'):
                            if os.path.exists(path):
                                try:
                                    with open(path, 'r', encoding='utf-8') as f:
                                        source = f.read()
                                    break
                                except Exception:
                                    pass
                    if source:
                        _window = self.js_bridge.window
                        _channel = self.channel
                        _js_bridge = self.js_bridge
                        def _after_qwebchannel_loaded(_result=None):
                            _channel.registerObject('external', _js_bridge)
                            qt_platform.inject_pywebview(getattr(qt_platform, "renderer", "qt"), _window)
                        try:
                            self.webview.page().runJavaScript(source, 0, _after_qwebchannel_loaded)
                        except TypeError:
                            self.webview.page().runJavaScript(source, _after_qwebchannel_loaded)
                        return
                    else:
                        qt_platform.inject_pywebview(getattr(qt_platform, "renderer", "qt"), self.js_bridge.window)
                else:
                    frame = self.webview.page().mainFrame()
                    frame.addToJavaScriptWindowObject('external', self.js_bridge)
                    qt_platform.inject_pywebview(getattr(qt_platform, "renderer", "qt"), self.js_bridge.window)
            except Exception as e:
                logger.error("patched_set_js_api error: %s", e)
                if old_set_js_api:
                    old_set_js_api(self)


        qt_platform.BrowserView._set_js_api = patched_set_js_api

        # QWebEnginePage varsayılanı #ffffff (beyaz) gelir; yeniden çizim veya başlangıçta
        # beyaz flaş ("pır pır") oluşmaması için pencere + WebEnginePage arka planını eşle.
        if not getattr(qt_platform.BrowserView.__init__, "_suylios_bg_patched", False):
            _orig_bv_init = qt_platform.BrowserView.__init__

            def _patched_bv_init(self, window_obj):
                _orig_bv_init(self, window_obj)
                try:
                    from qtpy import QtCore as _QtCore
                    from qtpy.QtGui import QColor as _QColor

                    class _BgSync(_QtCore.QObject):
                        apply_bg = _QtCore.Signal(str)

                    sync = _BgSync(self)

                    def _apply_bg_slot(hex_col: str) -> None:
                        col = _QColor(hex_col)
                        if not col.isValid():
                            return
                        pal = self.palette()
                        pal.setColor(self.backgroundRole(), col)
                        self.setPalette(pal)
                        wv = getattr(self, "webview", None)
                        if wv is not None:
                            try:
                                wv.page().setBackgroundColor(col)
                            except Exception:
                                pass

                    sync.apply_bg.connect(_apply_bg_slot)
                    self._suylios_bg_sync = sync
                    self._suylios_bg_trigger = sync.apply_bg
                    _apply_bg_slot(self.background_color.name() if hasattr(self, "background_color") else _get_theme_bg_color())
                except Exception as bg_exc:
                    logger.debug("BrowserView background sync skipped: %s", bg_exc)

            _patched_bv_init._suylios_bg_patched = True  # type: ignore[attr-defined]
            qt_platform.BrowserView.__init__ = _patched_bv_init

        logger.info("Applied pywebview QtWebChannel runtime patch for Linux.")
    except Exception as exc:
        logger.debug("Could not apply pywebview QtWebChannel patch: %s", exc)


def _linux_has_qt_webengine() -> bool:
    """Return True if Qt + QtWebEngine Python bindings are installed cleanly."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import importlib.util
        return (
            importlib.util.find_spec("PyQt6") is not None
            and importlib.util.find_spec("qtpy") is not None
            and importlib.util.find_spec("PyQt6.QtWebEngineWidgets") is not None
        )
    except Exception:
        return False


def main() -> None:
    """Launch the Suylios Downloader application."""
    _ensure_single_instance(bridge_holder=None)
    use_qt_on_linux = _linux_has_qt_webengine()
    if use_qt_on_linux:
        _ensure_pywebview_webchannel()
    logger.info("%s v%s starting …", APP_NAME, APP_VERSION)
    logger.info("Portable mode: %s", config.is_portable())
    logger.info("Download directory: %s", config.get_download_dir())
    logger.info("FFmpeg path: %s", config.get_ffmpeg_path())
    if _log_file_path:
        logger.info("Log file: %s", _log_file_path)

    bridge = Bridge()
    try:
        from src.extractors.gallery_ext import cleanup_stale_temp_dirs
        threading.Thread(target=cleanup_stale_temp_dirs, daemon=True, name="temp-cleanup").start()
    except Exception:
        pass
    try:
        doh_prov = str(config.get("doh_provider", "disabled") or "disabled")
        if doh_prov not in ("disabled", "off", "none", ""):
            from src.engine.dns_proxy import dns_proxy
            threading.Thread(
                target=dns_proxy.configure,
                args=(
                    doh_prov,
                    str(config.get("dpi_mode", "superonline_oob") or "superonline_oob"),
                    str(config.get("doh_custom_url", "") or ""),
                ),
                daemon=True,
                name="dns-proxy-init",
            ).start()
    except Exception:
        pass
    ui_path = _resolve_ui_path()
    logger.info("UI path: %s", ui_path)

    # Start scheduler / auto-shutdown background loop
    sched_thread = threading.Thread(target=_scheduler_and_shutdown_loop, args=(bridge,), daemon=True, name="scheduler")
    sched_thread.start()

    # Start background clipboard watcher (handles Anında İndir even when hidden/unfocused)
    clip_thread = threading.Thread(target=_clipboard_watcher_loop, args=(bridge,), daemon=True, name="clipboard-watcher")
    clip_thread.start()

    # Start system tray icon (background thread)
    tray_thread = threading.Thread(target=_create_tray_icon, args=(bridge,), daemon=True, name="tray")
    tray_thread.start()

    # Determine if we should load a URL (dev server) or a file
    if os.environ.get("SUYLIOS_DEV_URL"):
        url = os.environ["SUYLIOS_DEV_URL"]
        logger.info("Using dev URL: %s", url)
    elif Path(ui_path).is_file():
        url = ui_path
    else:
        url = "data:text/html,<h1>Suylios Downloader</h1><p>UI files not found.</p>"

    window = webview.create_window(
        title=APP_NAME,
        url=url,
        js_api=bridge,
        width=1200,
        height=800,
        min_size=(900, 600),
        frameless=True,
        easy_drag=False,
        text_select=False,
        zoomable=True,
        background_color=_get_theme_bg_color(),
        hidden=config.get("start_minimized", False),
    )
    bridge.set_window(window)
    _ensure_single_instance(bridge_holder=bridge)

    def _on_ready() -> None:
        try:
            if config.get("start_minimized", False):
                window.minimize()
                window.show()
            else:
                x, y, work_w, work_h = bridge._get_work_area()
                win_w = min(1200, work_w)
                win_h = min(800, work_h)
                cx = x + max(0, (work_w - win_w) // 2)
                cy = y + max(0, (work_h - win_h) // 2)
                try:
                    window.resize(win_w, win_h)
                except Exception:
                    pass
                window.move(cx, cy)
                window.show()
        except Exception as exc:
            logger.error("Window initial placement error: %s", exc)
            try:
                window.show()
            except Exception:
                pass

    window.events.loaded += _on_ready  # type: ignore[attr-defined]

    def _on_closing() -> bool:
        """Intercept close: minimize to tray if background_mode is enabled, else quit."""
        if bridge._force_quit:
            bridge.shutdown()
            return True  # Actually close

        background_mode = config.get("background_mode", False)
        active = bridge._dm.get_active_count()
        scheduled = sum(1 for t in bridge._dm.get_all_tasks() if t.get("scheduled_at", 0) > 0)

        if background_mode or active > 0 or scheduled > 0:
            try:
                window.hide()
                if getattr(bridge, "_first_tray_notify", True):
                    bridge._first_tray_notify = False
                    if hasattr(bridge, "_tray_icon") and bridge._tray_icon:
                        bridge._tray_icon.notify(
                            "Suylios Downloader arka planda çalışmaya devam ediyor. Açmak veya kapatmak için gizli simgelere göz atın.",
                            "Uygulama Arka Plana Taşındı"
                        )
            except Exception as exc:
                logger.error("hide window error: %s", exc)
            return False  # Don't actually close

        bridge.shutdown()
        return True

    window.events.closing += _on_closing  # type: ignore[attr-defined]

    storage_dir = config.get_data_dir() / "webview"
    try:
        storage_dir.mkdir(parents=True, exist_ok=True)
        # Clear stale WebKit / QtWebEngine HTTP disk caches so updated local UI files
        # (index.html, app.js, style.css) are always loaded fresh; localStorage is kept intact.
        import shutil as _shutil
        _cache_dirs = [storage_dir / "cache"]
        if sys.platform.startswith("linux"):
            _xdg_cache = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
            for _app_key in {Path(sys.argv[0]).name, Path(sys.executable).name, "main.py"}:
                if _app_key:
                    _cache_dirs.append(_xdg_cache / _app_key / "QtWebEngine" / "pywebview" / "Cache")
        for _cd in _cache_dirs:
            if _cd.exists():
                _shutil.rmtree(str(_cd), ignore_errors=True)
    except Exception:
        pass

    start_kwargs: dict[str, Any] = {
        "debug": ("--debug" in sys.argv),
        "private_mode": False,
        "storage_path": str(storage_dir),
    }
    if sys.platform.startswith("linux") and not use_qt_on_linux:
        start_kwargs["gui"] = "gtk"
    webview.start(**start_kwargs)
    try:
        bridge.shutdown()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
