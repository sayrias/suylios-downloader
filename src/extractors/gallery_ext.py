"""
Suylios Downloader - gallery-dl Extractor.

Wraps the gallery-dl Python library for downloading image galleries
from hundreds of sites (SimpCity, Danbooru, Gelbooru, e-hentai, Imgur, …).

Subprocess-based download: each concurrent download runs gallery-dl in its
own Python subprocess, guaranteeing zero shared module-level state.
"""

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from src.extractors.base_extractor import BaseExtractor, ExtractionError, ExtractionCancelled

logger = logging.getLogger(__name__)


# ======================================================================
# Global subprocess registry — ensures gallery-dl processes are killed
# when tasks are cancelled or the app shuts down.
# ======================================================================

import atexit

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: dict[str, list["subprocess.Popen"]] = {}   # uid -> list of procs


_GDL_INFO_CACHE_LOCK = threading.Lock()
_GDL_INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_SIMPCITY_META_LOCK = threading.Lock()
_SIMPCITY_LAST_META_TS = 0.0

_PLUGINS_LOADED_LOCK = threading.Lock()
_PLUGINS_LOADED = False


def _register_proc(uid: str, proc: "subprocess.Popen") -> None:
    with _ACTIVE_PROCS_LOCK:
        if uid not in _ACTIVE_PROCS:
            _ACTIVE_PROCS[uid] = []
        _ACTIVE_PROCS[uid].append(proc)


def _unregister_proc(uid: str, proc: "subprocess.Popen | None" = None) -> None:
    with _ACTIVE_PROCS_LOCK:
        if uid in _ACTIVE_PROCS:
            if proc is not None and proc in _ACTIVE_PROCS[uid]:
                _ACTIVE_PROCS[uid].remove(proc)
            if proc is None or not _ACTIVE_PROCS[uid]:
                _ACTIVE_PROCS.pop(uid, None)


def _terminate_proc(proc: "subprocess.Popen", force: bool = False) -> None:
    """Terminate (or kill) a subprocess and its entire POSIX process group."""
    if os.name != "nt":
        try:
            pgid = os.getpgid(proc.pid)
            sig = signal.SIGKILL if force else signal.SIGTERM
            os.killpg(pgid, sig)
            return
        except Exception:
            pass
    try:
        if force:
            proc.kill()
        else:
            proc.terminate()
    except Exception:
        pass


def kill_procs_for_task(uid: str) -> None:
    """Immediately kill all subprocesses for a specific task ID."""
    with _ACTIVE_PROCS_LOCK:
        procs = _ACTIVE_PROCS.pop(uid, [])
    for p in procs:
        _terminate_proc(p, force=False)
    for p in procs:
        try:
            p.wait(timeout=1.5)
        except Exception:
            _terminate_proc(p, force=True)


def kill_all_gallery_dl_procs() -> None:
    """Terminate all running subprocesses across all tasks. Safe to call at any time."""
    with _ACTIVE_PROCS_LOCK:
        procs = [p for plist in _ACTIVE_PROCS.values() for p in plist]
        _ACTIVE_PROCS.clear()
    for p in procs:
        _terminate_proc(p, force=False)
    # Give them a moment to exit, then force-kill
    for p in procs:
        try:
            p.wait(timeout=2)
        except Exception:
            _terminate_proc(p, force=True)


def _resolve_temp_base(dest: Path) -> Path:
    """Resolve a staging temp directory on the same disk as downloads.

    Avoids Linux RAM-backed ``/tmp`` tmpfs quota (``Errno 122``) and turns
    watcher moves into O(1) same-filesystem atomic renames.
    """
    candidates: list[Path] = []
    try:
        from src.config import config as app_config
        dl_root = Path(app_config.get_download_dir()).resolve()
        try:
            same_dev = os.stat(dest).st_dev == os.stat(dl_root).st_dev
        except OSError:
            same_dev = False
        if same_dev:
            candidates.append(dl_root / ".suylios_tmp")
        else:
            candidates.append(dest.parent / ".suylios_tmp")
            candidates.append(dl_root / ".suylios_tmp")
        candidates.append(Path(app_config.get_data_dir()) / "TempDownloads")
    except Exception:
        pass

    if os.name == "nt":
        _appdata_local = Path(
            os.environ.get("LOCALAPPDATA", "") or str(Path.home() / "AppData" / "Local")
        )
        candidates.append(_appdata_local / "Programs" / "SuyliosDownloader" / "TempDownloads")
    else:
        candidates.append(Path(tempfile.gettempdir()) / "SuyliosDownloader" / "TempDownloads")

    for cand in candidates:
        try:
            cand.mkdir(parents=True, exist_ok=True)
            return cand
        except OSError:
            continue
    fallback = Path(tempfile.gettempdir()) / "SuyliosDownloader" / "TempDownloads"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def cleanup_stale_temp_dirs() -> int:
    """Remove leftover task temp subdirectories not tracked by any active process."""
    with _ACTIVE_PROCS_LOCK:
        active_uids = set(_ACTIVE_PROCS.keys())

    roots: list[Path] = []
    try:
        from src.config import config as app_config
        roots.append(Path(app_config.get_download_dir()).resolve() / ".suylios_tmp")
        roots.append(Path(app_config.get_data_dir()) / "TempDownloads")
    except Exception:
        pass
    if os.name == "nt":
        _appdata_local = Path(
            os.environ.get("LOCALAPPDATA", "") or str(Path.home() / "AppData" / "Local")
        )
        roots.append(_appdata_local / "Programs" / "SuyliosDownloader" / "TempDownloads")
    else:
        roots.append(Path(tempfile.gettempdir()) / "SuyliosDownloader" / "TempDownloads")

    removed = 0
    seen: set[str] = set()
    for root in roots:
        key = str(root)
        if key in seen or not root.is_dir():
            continue
        seen.add(key)
        for child in list(root.iterdir()):
            if child.name in active_uids:
                continue
            try:
                if child.is_dir():
                    shutil.rmtree(str(child), ignore_errors=True)
                    removed += 1
                else:
                    child.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                pass
    return removed


# Kill all subprocesses when the Python interpreter exits
atexit.register(kill_all_gallery_dl_procs)


# ======================================================================
# Thread-Local gallery-dl config proxy (used by extract_info only)
# ======================================================================

class _TLConfigProxy:
    """
    Drop-in replacement for gallery-dl's global ``_config`` dict.

    Every thread gets its own independent config store so concurrent
    downloads can call ``gdl_config.clear()`` and ``gdl_config.set()``
    without clobbering each other.
    """

    _tl: threading.local

    def __init__(self) -> None:
        object.__setattr__(self, "_tl", threading.local())

    # ---- internal accessor ----
    def _d(self) -> dict:
        tl = object.__getattribute__(self, "_tl")
        if not hasattr(tl, "cfg"):
            tl.cfg = {}
        return tl.cfg

    # ---- full dict interface ----
    def __getitem__(self, k):          return self._d()[k]
    def __setitem__(self, k, v):       self._d()[k] = v
    def __delitem__(self, k):          del self._d()[k]
    def __contains__(self, k):         return k in self._d()
    def __len__(self):                 return len(self._d())
    def __iter__(self):                return iter(self._d())
    def __bool__(self):                return bool(self._d())
    def __repr__(self):                return repr(self._d())
    def clear(self):                   self._d().clear()
    def get(self, k, d=None):          return self._d().get(k, d)
    def items(self):                   return self._d().items()
    def values(self):                  return self._d().values()
    def keys(self):                    return self._d().keys()
    def update(self, *a, **kw):        self._d().update(*a, **kw)
    def pop(self, *a):                 return self._d().pop(*a)
    def setdefault(self, k, d=None):   return self._d().setdefault(k, d)
    def copy(self):                    return self._d().copy()


_TL_CONFIG_INSTALLED = False
_TL_CONFIG_LOCK = threading.Lock()


def _ensure_thread_local_config() -> None:
    """Install the thread-local config proxy into gallery-dl (once)."""
    global _TL_CONFIG_INSTALLED
    if _TL_CONFIG_INSTALLED:
        return
    with _TL_CONFIG_LOCK:
        if _TL_CONFIG_INSTALLED:
            return
        try:
            import gallery_dl.config as _gdlcfg
            _gdlcfg._config = _TLConfigProxy()
            _TL_CONFIG_INSTALLED = True
            logger.info("gallery-dl thread-local config proxy installed.")
        except Exception as exc:
            logger.warning("Could not install thread-local gallery-dl config: %s", exc)


# ======================================================================
# GalleryDLExtractor
# ======================================================================

class GalleryDLExtractor(BaseExtractor):
    """gallery-dl based extractor for image/gallery sites."""

    # ------------------------------------------------------------------
    # Capability
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_gdl_plugins_dir() -> str:
        try:
            overlay_dir = app_config.get_data_dir() / "runtime" / "plugins_active" / "gdl_plugins"
            if overlay_dir.is_dir() and any(overlay_dir.glob("*.py")):
                return str(overlay_dir.resolve())
        except Exception:
            pass
        return os.path.abspath(os.path.join(os.path.dirname(__file__), "gdl_plugins"))

    @staticmethod
    def _load_gdl_plugins() -> None:
        global _PLUGINS_LOADED
        if _PLUGINS_LOADED:
            return
        with _PLUGINS_LOADED_LOCK:
            if _PLUGINS_LOADED:
                return
            try:
                import gallery_dl.extractor
                plugins_dir = GalleryDLExtractor._resolve_gdl_plugins_dir()
                if os.path.isdir(plugins_dir):
                    files = [f for f in os.listdir(plugins_dir) if f.endswith(".py") and not f.startswith("__")]
                    if hasattr(gallery_dl.extractor, "_modules_path") and hasattr(gallery_dl.extractor, "add_module"):
                        loaded = gallery_dl.extractor._modules_path(plugins_dir, files)
                        for mod in loaded:
                            gallery_dl.extractor.add_module(mod)
                _PLUGINS_LOADED = True
            except Exception:
                pass

    @staticmethod
    def can_handle(url: str) -> bool:
        if not url:
            return False
        GalleryDLExtractor._load_gdl_plugins()
        try:
            import gallery_dl.extractor
            result = gallery_dl.extractor.find(url)
            if result is not None:
                return True
        except Exception:
            pass
        url_lower = url.lower()
        if any(domain in url_lower for domain in (
            "motherless.xxx", "motherless.com", "goonbox.cr", "goonbox.cc",
            "simpcity.cr", "simpcity.su", "danbooru", "gelbooru",
            "e-hentai", "imgur.com", "imgbox.com", "realbooru", "rule34.xxx",
        )):
            return True
        return False

    # ------------------------------------------------------------------
    # Cookie / Proxy helpers (used by extract_info)
    # ------------------------------------------------------------------

    def _configure_cookies_and_proxy(self, gdl_config, url: str) -> None:
        from src.config import config
        proxy_val = getattr(self, "_app_proxy", "") or config.get_effective_proxy()
        if proxy_val:
            gdl_config.set(("extractor",), "proxy", proxy_val)
            gdl_config.set(("downloader",), "proxy", proxy_val)

        task_url = (url or getattr(self, "_task_url", "")).lower()
        sites = config.get("site_settings", {})
        custom_sites = {
            cs.get("key", ""): cs.get("domain", "")
            for cs in config.get("custom_sites", [])
            if isinstance(cs, dict)
        }

        best_cookie = ""
        other_cookie = ""

        for site_key, s_data in sites.items():
            if not isinstance(s_data, dict):
                continue
            cookies_val = s_data.get("cookies", "").strip()
            if not cookies_val:
                continue
            if site_key == "other":
                other_cookie = cookies_val
                continue
            match_key = "youtu" if site_key == "youtube" else site_key
            domain_key = custom_sites.get(site_key, "")
            key_dotted = site_key.replace("_", ".").replace("-", ".")
            key_stripped = site_key.replace("_", "").replace(".", "").replace("-", "")
            url_stripped = task_url.replace("_", "").replace(".", "").replace("-", "")
            is_match = (
                match_key in task_url
                or (domain_key and domain_key.lower() in task_url)
                or key_dotted in task_url
                or (len(key_stripped) > 3 and key_stripped in url_stripped)
            )
            if is_match:
                best_cookie = cookies_val
                break

        final_cookie = best_cookie or other_cookie
        if final_cookie:
            if Path(final_cookie).is_file():
                gdl_config.set(("extractor",), "cookies", str(final_cookie))
                gdl_config.set(("downloader",), "cookies", str(final_cookie))
            elif final_cookie.lower() in (
                "chrome", "edge", "firefox", "brave", "opera", "vivaldi", "safari", "chromium"
            ):
                gdl_config.set(("extractor",), "cookies-from-browser", final_cookie.lower())
                gdl_config.set(("downloader",), "cookies-from-browser", final_cookie.lower())

    def _configure_gdl_base(self, gdl_config, url: str) -> None:
        from src.config import config
        if config.is_portable():
            from src.config import _get_app_root
            gdl_cache = _get_app_root() / "data" / "gdl_cache"
            gdl_cache.mkdir(parents=True, exist_ok=True)
            gdl_config.set(("cache",), "file", str(gdl_cache / "cache.sqlite3"))

        gdl_config.set(("extractor",), "user-agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
        gdl_config.set(("downloader",), "user-agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
        gdl_config.set(("extractor", "reddit"), "comments", 0)
        gdl_config.set(("extractor", "reddit"), "morecomments", False)
        gdl_config.set(("extractor",), "sleep-request", 0)
        gdl_config.set(("extractor",), "sleep", 0)
        gdl_config.set(("extractor",), "retries", 3)
        gdl_config.set(("extractor",), "timeout", 15)
        gdl_config.set(("extractor",), "verify", False)
        gdl_config.set(("downloader",), "retries", 3)
        gdl_config.set(("downloader",), "timeout", 15)
        gdl_config.set(("downloader",), "chunk-size", "1M")
        # Ensure fast retries without backoff
        gdl_config.set(("downloader",), "retries", 3)
        gdl_config.set(("downloader", "http"), "chunk-size", "1M")
        gdl_config.set(("downloader",), "part", True)
        gdl_config.set(("downloader", "http"), "verify", False)

        if "gofile.io" in url:
            gdl_config.set(("extractor", "gofile"), "retries", 0)
            gdl_config.set(("extractor", "gofile"), "timeout", 5)
            gdl_config.set(("extractor",), "retries", 0)
            gdl_config.set(("extractor",), "timeout", 5)

        # SimpCity: CDN (simp6.cuckcapital.cr, goonbox.cr) hotlink koruması
        # için Referer header'ı şart. Ayrıca Instagram embed'leri 401 döndürdüğünden
        # instagram child extractor'ı devre dışı bırakıyoruz.
        _SIMPCITY_DOMAINS = ("simpcity.cr", "simpcity.su", "simpcity.to")
        if any(d in url.lower() for d in _SIMPCITY_DOMAINS):
            # Ana domain'i referer olarak belirle
            from urllib.parse import urlparse as _urlparse
            _parsed = _urlparse(url)
            _origin = f"{_parsed.scheme}://{_parsed.netloc}"
            # Extractor katmanına Referer header'ı ekle
            gdl_config.set(("extractor",), "headers", {"Referer": _origin})
            # Downloader (http) katmanına da ekle — CDN burada kontrol eder
            gdl_config.set(("downloader", "http"), "headers", {"Referer": _origin})
            # Instagram embed'lerini atla (401 Unauthorized)
            existing_bl = []
            try:
                existing_bl = gdl_config.get(("extractor",), "blacklist") or []
            except Exception:
                pass
            if "instagram" not in existing_bl:
                existing_bl = list(existing_bl) + ["instagram"]
            gdl_config.set(("extractor",), "blacklist", existing_bl)
            # Daha toleranslı retry/timeout
            gdl_config.set(("extractor",), "retries", 5)
            gdl_config.set(("downloader",), "retries", 5)

        # Blocklist implementation: use gallery-dl's extractor.blacklist config key
        # to block certain child extractor domains.
        # Only applies when the main task URL is NOT from that domain.
        blocklist = config.get("blocklist", [])
        if blocklist:
            url_lower = url.lower()
            blocked_names = []
            for b in blocklist:
                bl_lower = str(b).lower().strip()
                if not bl_lower or bl_lower in url_lower:
                    continue  # Skip if this is the main URL's domain
                extractor_name = bl_lower.split(".")[0].replace("-", "")
                if extractor_name:
                    blocked_names.append(extractor_name)
            if blocked_names:
                gdl_config.set(("extractor",), "blacklist", blocked_names)

    # ------------------------------------------------------------------
    # Info
    # ------------------------------------------------------------------

    def extract_info(self, url: str) -> dict[str, Any]:
        global _SIMPCITY_LAST_META_TS
        with _GDL_INFO_CACHE_LOCK:
            if url in _GDL_INFO_CACHE:
                ts, cached_data = _GDL_INFO_CACHE[url]
                if (time.time() - ts) < 600:
                    return cached_data

        is_simpcity = "simpcity." in (url or "").lower()
        if is_simpcity:
            with _SIMPCITY_META_LOCK:
                gap = time.monotonic() - _SIMPCITY_LAST_META_TS
                if _SIMPCITY_LAST_META_TS > 0 and gap < 1.2:
                    time.sleep(1.2 - gap)
                try:
                    return self._extract_info_impl(url)
                finally:
                    _SIMPCITY_LAST_META_TS = time.monotonic()
        return self._extract_info_impl(url)

    def _extract_info_impl(self, url: str) -> dict[str, Any]:
        _ensure_thread_local_config()
        try:
            import gallery_dl  # noqa: F401
            from gallery_dl import config as gdl_config
            from gallery_dl.extractor import find as find_extractor
        except ImportError as exc:
            raise ExtractionError("gallery-dl is not installed. Run: pip install gallery-dl") from exc

        gdl_config.clear()
        self._configure_gdl_base(gdl_config, url)
        self._configure_cookies_and_proxy(gdl_config, url)
        self._load_gdl_plugins()

        extractor = find_extractor(url)
        if extractor is None:
            raise ExtractionError(f"gallery-dl cannot handle: {url}")

        from gallery_dl.extractor.common import Message as GDLMessage
        MSG_DIRECTORY = GDLMessage.Directory
        MSG_URL = GDLMessage.Url
        MSG_QUEUE = getattr(GDLMessage, "Queue", 6)

        items: list[dict[str, Any]] = []
        title = ""
        start_scan = time.time()
        scan_truncated = False
        last_exc: Optional[Exception] = None

        try:
            extractor.initialize()
            for msg in extractor:
                msg_type = msg[0] if msg else None
                if msg_type == MSG_DIRECTORY:
                    directory_data = msg[1] if len(msg) > 1 else {}
                    if isinstance(directory_data, dict):
                        title = (
                            directory_data.get("thread", {}).get("title", "")
                            or directory_data.get("gallery", {}).get("title", "")
                            or directory_data.get("album", {}).get("title", "")
                            or directory_data.get("title", "")
                        )
                        if not title:
                            title = str(directory_data.get("category", "Gallery"))
                elif msg_type == MSG_URL:
                    file_url = msg[1] if len(msg) > 1 else ""
                    file_meta = msg[2] if len(msg) > 2 else {}
                    if not title and isinstance(file_meta, dict):
                        if "thread" in file_meta and "title" in file_meta["thread"]:
                            title = file_meta["thread"]["title"]
                        elif "gallery" in file_meta and "title" in file_meta["gallery"]:
                            title = file_meta["gallery"]["title"]
                    if isinstance(file_meta, dict):
                        fname = file_meta.get("filename", Path(file_url).stem)
                        f_ext = file_meta.get("extension", "")
                    else:
                        fname = Path(file_url).stem
                        f_ext = ""
                    items.append({
                        "title": fname,
                        "url": file_url,
                        "extension": f_ext,
                        "duration": None,
                        "thumbnail": None,
                    })
                    if len(items) >= 1000 or (time.time() - start_scan) > 15.0:
                        scan_truncated = True
                        break
                elif msg_type == MSG_QUEUE:
                    queued_url = msg[1] if len(msg) > 1 else ""
                    queued_meta = msg[2] if len(msg) > 2 else {}
                    if not title and isinstance(queued_meta, dict):
                        if "thread" in queued_meta and "title" in queued_meta["thread"]:
                            title = queued_meta["thread"]["title"]
                        elif "gallery" in queued_meta and "title" in queued_meta["gallery"]:
                            title = queued_meta["gallery"]["title"]
                    if queued_url:
                        if isinstance(queued_meta, dict):
                            fname = (
                                queued_meta.get("description", "")
                                or queued_meta.get("title", "")
                                or Path(queued_url).stem
                            )
                        else:
                            fname = Path(queued_url).stem
                        items.append({
                            "title": str(fname) or queued_url,
                            "url": queued_url,
                            "is_queue_page": True,
                            "duration": None,
                            "thumbnail": None,
                        })
                    if len(items) >= 1000 or (time.time() - start_scan) > 15.0:
                        scan_truncated = True
                        break
        except Exception as exc:
            last_exc = exc
            logger.warning("gallery-dl metadata scan partial: %s", exc)

        if len(items) == 0:
            exc_msg = str(last_exc or "")
            if "simpcity." in (url or "").lower() and (
                "NotFoundError" in exc_msg
                or "Requested post could not be found" in exc_msg
                or "captcha" in exc_msg.lower()
                or "just a moment" in exc_msg.lower()
            ):
                raise ExtractionError(
                    "SimpCity bot/CAPTCHA doğrulaması istedi veya gönderi bulunamadı. "
                    "Tarayıcıda simpcity.cr sayfasını açıp doğrulamayı geçtikten sonra güncel cookies.txt dosyasını dışa aktarın."
                )
            if "AuthRequired" in exc_msg or "logged-in" in exc_msg or "403" in exc_msg:
                raise ExtractionError(
                    "gallery-dl bu linke erişirken 403 (Giriş/Cookie Gerekli) engeline takıldı: "
                    "'simpcity.cr' gibi sitelerdeki gizli/üyelik gerektiren konuları indirebilmek için "
                    "'Programlar ve Siteler' ayarlarında bu siteye (veya 'Diğer Siteler'e) "
                    "'Cookies Dosya Yolu' olarak kullandığınız tarayıcı adını "
                    "(Örn: chrome veya edge) ya da cookies.txt dosyanızı girmelisiniz."
                )
            raise ExtractionError(
                "gallery-dl bu linkten hiçbir içerik/metadata bulamadı veya 403 engeline takıldı."
            )

        is_playlist = len(items) > 1
        # Use a domain favicon as thumbnail for forum/gallery sites (actual CDN URLs often blocked by CORS)
        thumb_url = None
        try:
            import urllib.parse as _up
            parsed = _up.urlparse(url)
            thumb_url = f"https://www.google.com/s2/favicons?domain={parsed.netloc}&sz=128"
        except Exception:
            pass
        res_dict = {
            "title": title or self._title_from_url(url),
            "thumbnail": thumb_url,
            "duration": None,
            "formats": [{"format_id": "original", "ext": "mixed", "quality": "original", "filesize": 0}],
            "is_playlist": is_playlist,
            "item_count": 0 if scan_truncated else len(items),
            "playlist_items": items,
        }
        with _GDL_INFO_CACHE_LOCK:
            _GDL_INFO_CACHE[url] = (time.time(), res_dict)
        return res_dict

    # ------------------------------------------------------------------
    # Download — runs gallery-dl in an isolated subprocess per task
    # ------------------------------------------------------------------

    def download(
        self,
        url: str,
        output_path: str,
        format_id: str = "best",
        progress_hook: Optional[Callable[[dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        task_id: Optional[str] = None,
        **kwargs: Any,
    ) -> str:
        """Download via gallery-dl subprocess — fully isolated per concurrent download.

        Each call spawns a dedicated Python process so concurrent downloads
        never share gallery-dl's global state (pathfmt, config dict, extractor
        instances, etc.).  A file-watcher thread moves files to *dest*
        individually as soon as gallery-dl finishes writing them.
        """
        import sys, json, subprocess, tempfile

        if cancel_event is None:
            cancel_event = threading.Event()

        # ---- Final destination directory ----
        dest = Path(output_path).resolve()
        dest.mkdir(parents=True, exist_ok=True)

        # ---- Unique temp directory per task (same filesystem as downloads; avoids /tmp tmpfs quota) ----
        _uid = task_id or uuid.uuid4().hex[:12]
        temp_base = _resolve_temp_base(dest)
        temp_dir = temp_base / _uid
        temp_dir.mkdir(parents=True, exist_ok=True)

        last_file = ""
        downloaded_count = 0
        files_before = set(os.listdir(dest)) if dest.exists() else set()

        # ---- Fast Multi-Connection Range Downloader Check ----
        # If the URL is from Motherless, Bunkr, Gofile, Pixeldrain, Cyberdrop, or yields direct media files,
        # use 16 concurrent HTTP Range workers instead of slow single-threaded urllib3
        if any(k in url.lower() for k in ("motherless.", "bunkr.", "gofile.", "pixeldrain.", "cyberdrop.")):
            try:
                info_res = self.extract_info(url)
                items = info_res.get("playlist_items", []) or []
                if items:
                    from src.extractors.fast_downloader import download_file_fast
                    total_cnt = len(items)
                    for idx, item in enumerate(items, start=1):
                        if cancel_event and cancel_event.is_set():
                            raise ExtractionCancelled("Download cancelled")
                        file_url = item.get("url", "")
                        if not file_url or not (file_url.startswith("http://") or file_url.startswith("https://")):
                            continue
                        
                        if item.get("is_queue_page") or ("motherless.xxx/" in file_url.lower() and not re.search(r'\.(mp4|m4v|webm|mov|avi|jpg|jpeg|png|gif)($|\?)', file_url, re.I)):
                            try:
                                sub_res = self.extract_info(file_url)
                                sub_items = sub_res.get("playlist_items", []) or []
                                if sub_items and sub_items[0].get("url"):
                                    file_url = sub_items[0]["url"]
                                    if sub_items[0].get("title") and sub_items[0]["title"] != file_url:
                                        item["title"] = sub_items[0]["title"]
                                    if sub_items[0].get("extension"):
                                        item["extension"] = sub_items[0]["extension"]
                                else:
                                    logger.warning("No media URL resolved from sub-page %s, skipping.", file_url)
                                    continue
                            except Exception as sub_e:
                                logger.warning("Could not resolve direct media URL for sub-page %s: %s", file_url, sub_e)
                                continue

                        f_title = item.get("title", f"video_{idx}")
                        f_ext = item.get("extension", "")
                        if not f_ext and "." in file_url.rpartition("/")[-1].rpartition("?")[0]:
                            f_ext = file_url.rpartition("/")[-1].rpartition("?")[0].rpartition(".")[-1]
                        if not f_ext:
                            f_ext = "mp4" if any(w in file_url.lower() for w in ("video", "-videos", ".mp4", ".webm", ".mov")) else "jpg"
                        
                        safe_title = re.sub(r'[\\/*?:"<>|]', '_', str(f_title)).strip()
                        if not safe_title:
                            safe_title = f"media_{idx}"
                        out_file = dest / f"{safe_title}.{f_ext}"
                        if out_file.exists() and out_file.stat().st_size > 1024:
                            last_file = str(out_file)
                            continue
                        
                        disp_name = f"{safe_title}.{f_ext}"
                        item_headers = dict(item.get("headers", {}) or item.get("_http_headers", {}) or {})
                        if "motherless." in url.lower() or "motherlessmedia.com" in file_url.lower():
                            item_headers["Referer"] = "https://motherless.xxx/"
                            item_headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                        
                        if progress_hook:
                            progress_hook({
                                "status": "downloading",
                                "filename": disp_name,
                                "item_index": idx,
                                "item_count": total_cnt,
                                "item_title": str(f_title),
                                "downloaded_bytes": 0,
                                "total_bytes": 0,
                                "speed": 0,
                            })
                        
                        download_file_fast(
                            url=file_url,
                            target_path=out_file,
                            headers=item_headers,
                            progress_hook=progress_hook,
                            cancel_event=cancel_event,
                            pause_event=kwargs.get("pause_event"),
                            display_name=disp_name,
                            item_idx=idx,
                            item_cnt=total_cnt,
                            num_workers=None
                        )
                        last_file = str(out_file)
                    
                    if last_file and Path(last_file).exists():
                        return last_file
            except ExtractionCancelled:
                raise
            except Exception as e:
                if cancel_event and cancel_event.is_set():
                    raise ExtractionCancelled("Download cancelled") from e
                logger.warning("Direct fast_downloader attempt failed (%s), falling back to subprocess...", e, exc_info=True)

        # ---- Build gallery-dl JSON config ----
        try:
            from src.config import config as app_config
        except Exception:
            app_config = {}  # type: ignore[assignment]

        UA = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
        gdl_cfg: dict = {
            "extractor": {
                "base-directory": str(temp_dir),
                "directory": [],
                "filename": "{filename}.{extension}",
                "sleep-request": 0,
                "sleep": 0,
                "retries": 3,
                "timeout": 15,
                "verify": False,
                "user-agent": UA,
            },
            "downloader": {
                "retries": 3,
                "timeout": 15,
                "verify": False,
                "user-agent": UA,
                "chunk-size": "1M",
                "part": True,
                "http": {
                    "verify": False,
                    "chunk-size": "1M",
                },
            },
            "output": {"mode": "null"},
        }
        for _sub in (
            "turbo", "filester", "bunkr", "imgbox", "cyberdrop",
            "reddit", "imgur", "pixeldrain", "simpcity", "goonbox",
            "hizliresim", "rule34", "gelbooru", "danbooru",
        ):
            gdl_cfg["extractor"][_sub] = {"directory": []}

        plugins_dir = GalleryDLExtractor._resolve_gdl_plugins_dir()
        if os.path.exists(plugins_dir):
            gdl_cfg["extractor"]["module-sources"] = [plugins_dir]

        if "gofile.io" in url:
            gdl_cfg["extractor"]["gofile"] = {"retries": 0, "timeout": 5}

        # SimpCity: CDN (simp6.cuckcapital.cr, goonbox.cr) hotlink koruması için
        # Referer + Origin header'ları zorunlu. Instagram embed'leri 401 verdiğinden blacklist'e ekliyoruz.
        try:
            from src.engine.site_registry import site_registry
            _SIMPCITY_DOMAINS = tuple(site_registry.get_domains_for("simpcity", ["simpcity.cr", "simpcity.su", "simpcity.to", "simpcity.org"]))
        except Exception:
            _SIMPCITY_DOMAINS = ("simpcity.cr", "simpcity.su", "simpcity.to", "simpcity.org")
        if any(d in url.lower() for d in _SIMPCITY_DOMAINS):
            from urllib.parse import urlparse as _urlparse
            _p = _urlparse(url)
            _origin = f"{_p.scheme}://{_p.netloc}"
            _headers = {
                "Referer": _origin + "/",
                "Origin": _origin,
            }
            # Extractor headers
            gdl_cfg["extractor"]["headers"] = _headers
            # Downloader → http headers (CDN burada kontrol eder)
            gdl_cfg["downloader"]["http"]["headers"] = _headers
            # Simpcity extractor'a da özel olarak ekle
            gdl_cfg["extractor"]["simpcity"] = dict(
                gdl_cfg["extractor"].get("simpcity") or {"directory": []},
                headers=_headers,
                retries=3,
            )
            # Instagram embed'lerini atla
            _bl = list(gdl_cfg["extractor"].get("blacklist") or [])
            if "instagram" not in _bl:
                _bl.append("instagram")
            gdl_cfg["extractor"]["blacklist"] = _bl
            # Büyük video CDN'lerinde (fsc*.cdn.cr, turbocdn.st, sweetbonanza.cuckcapital.cr)
            # 8 sn okuma limiti kesintiye yol açıyordu; 25 sn timeout + 4 retry.
            gdl_cfg["extractor"]["retries"] = 3
            gdl_cfg["downloader"]["retries"] = 4
            gdl_cfg["downloader"]["timeout"] = 25
            gdl_cfg["downloader"]["http"]["timeout"] = 25

        # Blocklist: Use gallery-dl's "blacklist" config to block child extractor domains.
        # "extractor.blacklist" is the correct gallery-dl config key that prevents
        # certain extractors from being invoked for child/queued URLs.
        # Only applies when the main URL is NOT from the blocked domain.
        try:
            blocklist = app_config.get("blocklist", []) or []  # type: ignore[union-attr]
            url_lower_bl = url.lower()
            blocked_extractors = []
            for bl_entry in blocklist:
                bl_lower = str(bl_entry).lower().strip()
                if not bl_lower:
                    continue
                # If the main URL itself contains this keyword, skip — user wants to download it directly
                if bl_lower in url_lower_bl:
                    continue
                # Derive gallery-dl extractor name from domain keyword
                # e.g. "tiktok.com" -> "tiktok", "instagram.com" -> "instagram"
                extractor_name = bl_lower.split(".")[0].replace("-", "")
                if extractor_name:
                    blocked_extractors.append(extractor_name)
            if blocked_extractors:
                # gallery-dl's correct config key to block child extractors by category
                _existing_bl = list(gdl_cfg["extractor"].get("blacklist") or [])
                for _e in blocked_extractors:
                    if _e not in _existing_bl:
                        _existing_bl.append(_e)
                gdl_cfg["extractor"]["blacklist"] = _existing_bl
        except Exception:
            pass

        # Cookies
        task_url_lower = url.lower()
        sites: dict = {}
        try:
            sites = app_config.get("site_settings", {}) or {}  # type: ignore[union-attr]
        except Exception:
            pass
        custom_sites: dict = {}
        try:
            custom_sites = {
                cs.get("key", ""): cs.get("domain", "")
                for cs in (app_config.get("custom_sites", []) or [])  # type: ignore[union-attr]
                if isinstance(cs, dict)
            }
        except Exception:
            pass

        best_cookie = ""
        other_cookie = ""
        for site_key, s_data in sites.items():
            if not isinstance(s_data, dict):
                continue
            cookies_val = s_data.get("cookies", "").strip()
            if not cookies_val:
                continue
            if site_key == "other":
                other_cookie = cookies_val
                continue
            match_key = "youtu" if site_key == "youtube" else site_key
            domain_key = custom_sites.get(site_key, "")
            key_dotted = site_key.replace("_", ".").replace("-", ".")
            key_stripped = site_key.replace("_", "").replace(".", "").replace("-", "")
            url_stripped = task_url_lower.replace("_", "").replace(".", "").replace("-", "")
            if (
                match_key in task_url_lower
                or (domain_key and domain_key.lower() in task_url_lower)
                or key_dotted in task_url_lower
                or (len(key_stripped) > 3 and key_stripped in url_stripped)
            ):
                best_cookie = cookies_val
                break

        final_cookie = best_cookie or other_cookie
        if final_cookie:
            if Path(final_cookie).is_file():
                gdl_cfg["extractor"]["cookies"] = final_cookie
                gdl_cfg["downloader"]["cookies"] = final_cookie
            elif final_cookie.lower() in (
                "chrome", "edge", "firefox", "brave", "opera", "vivaldi", "safari", "chromium"
            ):
                gdl_cfg["extractor"]["cookies-from-browser"] = final_cookie.lower()

        # Proxy (manual proxy overrides embedded DoH/DPI local proxy)
        try:
            proxy_val = app_config.get_effective_proxy() if hasattr(app_config, "get_effective_proxy") else (app_config.get("proxy", "") or "")
            if proxy_val:
                gdl_cfg["extractor"]["proxy"] = proxy_val
                gdl_cfg["downloader"]["proxy"] = proxy_val
        except Exception:
            pass

        # Cache (portable mode)
        try:
            from src.config import _get_app_root
            if app_config.is_portable():  # type: ignore[union-attr]
                gdl_cache = _get_app_root() / "data" / "gdl_cache"
                gdl_cache.mkdir(parents=True, exist_ok=True)
                gdl_cfg["cache"] = {"file": str(gdl_cache / "cache.sqlite3")}
        except Exception:
            pass

        # Write config to temp JSON file
        cfg_path = ""
        try:
            cfg_fd, cfg_path = tempfile.mkstemp(suffix=".json", prefix="suylios_gdl_")
            with os.fdopen(cfg_fd, "w", encoding="utf-8") as fh:
                json.dump(gdl_cfg, fh, ensure_ascii=False)
        except Exception:
            cfg_path = ""

        # ---- File-watcher: move completed files to dest immediately ----
        _watcher_stop = threading.Event()
        _known_in_temp: set = set()
        dedup_enabled = bool(app_config.get("deduplicate_media", False)) if hasattr(app_config, "get") else False
        deduplicator = None
        if dedup_enabled:
            try:
                from src.engine.dedup import MediaDeduplicator
                deduplicator = MediaDeduplicator(dest)
            except Exception as dedup_init_exc:
                logger.debug("MediaDeduplicator init failed: %s", dedup_init_exc)

        _IN_PROGRESS_SUFFIXES = (
            ".part",
            ".tmp",
            ".ytdl",
            ".download",
            ".downloading",
            ".suylios-part",
            ".suylios-tmp",
        )

        def _is_temp_artifact(fp: Path) -> bool:
            name_low = fp.name.lower()
            if name_low.endswith((".suylios-part", ".suylios-part.meta", ".suylios-tmp", ".downloading")):
                return True
            if ".suylios-tmp." in name_low:
                return True
            return fp.suffix.lower() in _IN_PROGRESS_SUFFIXES

        def _clean_active_name(name: str) -> str:
            cleaned = re.sub(
                r"(?:\.suylios-tmp|\.suylios-part(?:\.meta)?|\.downloading|\.download|\.ytdl|\.part|\.tmp)+$",
                "",
                name,
                flags=re.IGNORECASE,
            )
            return cleaned or name

        # Speed tracking
        _speed_window: list = []  # list of (timestamp, bytes)
        _speed_lock = threading.Lock()

        def _calc_speed() -> float:
            """Return accurate download speed (bytes/sec) based on last 5s window."""
            now = time.monotonic()
            with _speed_lock:
                # Keep only last 5 seconds
                cutoff = now - 5.0
                while _speed_window and _speed_window[0][0] < cutoff:
                    _speed_window.pop(0)
                if len(_speed_window) < 2:
                    return 0.0
                delta_bytes = _speed_window[-1][1] - _speed_window[0][1]
                elapsed = _speed_window[-1][0] - _speed_window[0][0]
                return max(0.0, delta_bytes / elapsed) if elapsed > 0 else 0.0

        known_cnt = getattr(progress_hook, "_task", None) and getattr(progress_hook._task, "item_count", -1) or -1
        if not known_cnt or int(known_cnt) <= 1:
            known_cnt = -1
        else:
            known_cnt = int(known_cnt)

        def _move_new_files() -> None:
            nonlocal downloaded_count, last_file
            total_moved_bytes = 0
            _move_err_logged: set[str] = set()
            while not _watcher_stop.is_set():
                try:
                    if temp_dir.exists():
                        active_bytes = 0
                        active_filename = ""
                        for f in list(temp_dir.rglob("*")):
                            if not f.is_file():
                                continue
                            key = str(f.resolve())
                            # Track files still being written for live speed & progress
                            if _is_temp_artifact(f) or key not in _known_in_temp:
                                try:
                                    fsize = f.stat().st_size
                                    if fsize > 0 and not f.name.lower().endswith(".suylios-part.meta"):
                                        active_bytes += fsize
                                        if not active_filename:
                                            active_filename = _clean_active_name(f.name) if _is_temp_artifact(f) else f.name
                                except Exception:
                                    pass

                            if key in _known_in_temp:
                                continue
                            if _is_temp_artifact(f):
                                continue
                            
                            # Skip yt-dlp intermediate dash/format streams (.fdash-xxx.mp4, .f137.mp4) before ffmpeg merges them
                            if re.search(r'\.f(?:dash-)?\w+\.(?:mp4|m4a|webm|mp3|mkv)$', f.name, re.IGNORECASE):
                                continue
                            if not f.exists():
                                continue
                            _known_in_temp.add(key)
                            try:
                                file_size = 0
                                try:
                                    file_size = f.stat().st_size
                                except Exception:
                                    pass
                                # Recreate destination directory if it was deleted/moved while downloading
                                dest.mkdir(parents=True, exist_ok=True)
                                dst = dest / f.name
                                if dst.exists():
                                    stem, suffix = f.stem, f.suffix
                                    ctr = 1
                                    while dst.exists():
                                        dst = dest / f"{stem}_{ctr}{suffix}"
                                        ctr += 1
                                shutil.move(str(f), str(dst))
                                _move_err_logged.discard(key)
                                kept_dst = dst
                                removed_new = False
                                if deduplicator is not None:
                                    try:
                                        dres = deduplicator.check_and_register(dst)
                                        kept_dst = dres.kept_path
                                        removed_new = dres.is_duplicate and dres.removed_path == dst
                                    except Exception as dedup_exc:
                                        logger.debug("Dedup check failed for %s: %s", dst, dedup_exc)
                                if not removed_new:
                                    last_file = str(kept_dst)
                                    downloaded_count += 1
                                    if file_size > 0:
                                        total_moved_bytes += file_size
                                        with _speed_lock:
                                            _speed_window.append((time.monotonic(), total_moved_bytes))
                                    logger.debug("Watcher moved: %s -> %s", f.name, dst)
                                    if progress_hook:
                                        try:
                                            progress_hook({
                                                "status": "finished",
                                                "filename": str(kept_dst.name),
                                                "file_size": file_size,
                                                "item_index": downloaded_count,
                                                "item_count": known_cnt,
                                                "speed": _calc_speed(),
                                            })
                                        except BaseException:
                                            if cancel_event.is_set() or _watcher_stop.is_set():
                                                return
                                else:
                                    logger.debug("Watcher dropped duplicate: %s (kept %s)", dst.name, kept_dst.name)
                            except BaseException as mv_err:
                                if cancel_event.is_set() or _watcher_stop.is_set():
                                    return
                                if key not in _move_err_logged:
                                    _move_err_logged.add(key)
                                    logger.debug("Watcher move failed (retry next tick): %s", mv_err)
                                _known_in_temp.discard(key)

                        if active_bytes > 0 and progress_hook:
                            with _speed_lock:
                                _speed_window.append((time.monotonic(), total_moved_bytes + active_bytes))
                            try:
                                payload = {
                                    "status": "downloading",
                                    "downloaded_bytes": total_moved_bytes + active_bytes,
                                    "speed": _calc_speed(),
                                    "item_index": downloaded_count + 1 if known_cnt > 1 else downloaded_count,
                                    "item_count": known_cnt,
                                }
                                if active_filename:
                                    payload["filename"] = active_filename
                                progress_hook(payload)
                            except BaseException:
                                if cancel_event.is_set() or _watcher_stop.is_set():
                                    return
                except BaseException:
                    if cancel_event.is_set() or _watcher_stop.is_set():
                        return
                _watcher_stop.wait(0.4)

        watcher = threading.Thread(
            target=_move_new_files, daemon=True, name=f"gdl-watcher-{_uid}"
        )
        watcher.start()

        proc: Optional[subprocess.Popen] = None
        try:
            cmd = [sys.executable, "-m", "gallery_dl", "--config-ignore"]
            plugins_dir = GalleryDLExtractor._resolve_gdl_plugins_dir()
            if os.path.exists(plugins_dir):
                cmd += ["-X", plugins_dir]
            if cfg_path and os.path.exists(cfg_path):
                cmd += ["--config-json", cfg_path]
            cmd.append(url)
            logger.debug("gallery-dl subprocess: %s", " ".join(cmd))

            creation_flags = 0
            if os.name == "nt":
                # CREATE_NO_WINDOW: no console window
                # NOT CREATE_NEW_PROCESS_GROUP so CTRL+C propagates
                creation_flags = subprocess.CREATE_NO_WINDOW

            proc_env = os.environ.copy()
            proc_env["PYTHONWARNINGS"] = "ignore"
            overlay_py = app_config.get_data_dir() / "runtime" / "python_overlay_active"
            if overlay_py.is_dir():
                existing_pp = proc_env.get("PYTHONPATH", "")
                proc_env["PYTHONPATH"] = f"{overlay_py}{os.pathsep}{existing_pp}" if existing_pp else str(overlay_py)
            blocklist_cfg = app_config.get("blocklist", []) or []
            if isinstance(blocklist_cfg, list):
                proc_env["SUYLIOS_BLOCKLIST"] = ",".join(blocklist_cfg)
            elif isinstance(blocklist_cfg, str):
                proc_env["SUYLIOS_BLOCKLIST"] = blocklist_cfg

            # Pass Rust segmented transfer config to gallery-dl plugin (suylios_fast_dl.py)
            try:
                from src.engine.rust_bridge import locate_rust_engine
                rust_bin = locate_rust_engine() or ""
            except Exception:
                rust_bin = ""
            try:
                seg_en, seg_conns, seg_mode = app_config.get_segmented_settings()
            except Exception:
                seg_en, seg_conns, seg_mode = (True, 8, "adaptive")
            proc_env["SUYLIOS_RUST_ENGINE"] = str(rust_bin)
            proc_env["SUYLIOS_SEGMENTED"] = "1" if seg_en else "0"
            proc_env["SUYLIOS_SEG_CONNS"] = str(seg_conns)
            proc_env["SUYLIOS_SEG_MODE"] = str(seg_mode)
            try:
                proc_env["SUYLIOS_SPEED_LIMIT"] = str(int(app_config.get("speed_limit", 0) or 0))
                eff_proxy = app_config.get_effective_proxy() if hasattr(app_config, "get_effective_proxy") else (app_config.get("proxy", "") or "")
                proc_env["SUYLIOS_PROXY"] = str(eff_proxy or "")
            except Exception:
                proc_env["SUYLIOS_SPEED_LIMIT"] = "0"
                proc_env["SUYLIOS_PROXY"] = ""

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
                start_new_session=(os.name != "nt"),
                env=proc_env,
            )

            # Register so app shutdown / cancel can kill this proc
            _register_proc(_uid, proc)

            # Cancel-watcher: terminates proc the moment cancel_event fires,
            # even if the stdout loop is blocked waiting for output.
            _proc_done = threading.Event()

            def _cancel_watcher_fn() -> None:
                while not _proc_done.is_set():
                    if cancel_event.is_set():
                        _terminate_proc(proc, force=False)
                        return
                    _proc_done.wait(0.3)

            _cancel_thread = threading.Thread(
                target=_cancel_watcher_fn, daemon=True, name=f"gdl-cancel-{_uid}"
            )
            _cancel_thread.start()

            _ddos_guard_hit = False
            _disk_quota_hit = False
            _not_found_hit = False
            _captcha_hit = False
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    if line:
                        logger.debug("gdl[%s]: %s", _uid[:8], line)
                        low_line = line.lower()
                        if "ddos-guard challenge" in low_line or "challengeerror" in low_line:
                            _ddos_guard_hit = True
                        if "notfounderror" in low_line or "requested post could not be found" in low_line:
                            _not_found_hit = True
                        if "/captcha" in low_line or "just a moment" in low_line:
                            _captcha_hit = True
                        if (
                            "errno 122" in low_line
                            or "disk quota exceeded" in low_line
                            or "errno 28" in low_line
                            or "no space left on device" in low_line
                        ):
                            _disk_quota_hit = True
                        if "[suylios-rust]" in line and progress_hook:
                            try:
                                rust_detail = line.split("[suylios-rust]", 1)[1].strip()
                                progress_hook({
                                    "status": "downloading",
                                    "status_detail": rust_detail,
                                    "item_index": downloaded_count + 1 if known_cnt > 1 else downloaded_count,
                                    "item_count": known_cnt,
                                    "speed": _calc_speed(),
                                })
                            except Exception:
                                pass
                        elif progress_hook and (line.startswith("#") or "downloading " in line.lower()):
                            try:
                                payload = {
                                    "status": "downloading",
                                    "status_detail": "",
                                    "item_index": downloaded_count + 1 if known_cnt > 1 else downloaded_count,
                                    "item_count": known_cnt,
                                    "speed": _calc_speed(),
                                }
                                m_idx = re.search(r'\[\s*(\d+)\s*/\s*(\d+)\s*\]', line)
                                if m_idx:
                                    payload["item_index"] = int(m_idx.group(1))
                                    payload["item_count"] = int(m_idx.group(2))
                                elif line.startswith("# ") and ("/" in line or "." in line):
                                    fname = line[2:].strip().split()[0].rpartition("/")[-1].rpartition("?")[0]
                                    if fname and "." in fname:
                                        payload["filename"] = fname
                                progress_hook(payload)
                            except Exception:
                                pass
                    if cancel_event.is_set():
                        break  # cancel-watcher already called proc.terminate()

                rc = proc.wait()
                logger.debug("gallery-dl exited with code %d (task %s)", rc, _uid)
            finally:
                _proc_done.set()
                _cancel_thread.join(timeout=2)

            if cancel_event.is_set():
                raise ExtractionCancelled("gallery-dl download was cancelled")

            if _disk_quota_hit and downloaded_count == 0:
                raise ExtractionError(
                    "Disk alanı veya geçici dizin kotası doldu (Errno 122/28). Diskinizde boş yer açın ve tekrar deneyin."
                )

            if (_not_found_hit or _captcha_hit) and downloaded_count == 0 and "simpcity." in (url or "").lower():
                raise ExtractionError(
                    "SimpCity bot/CAPTCHA doğrulaması istedi veya gönderi bulunamadı. "
                    "Tarayıcıda simpcity.cr sayfasını açıp doğrulamayı geçtikten sonra güncel cookies.txt dosyasını dışa aktarın."
                )

            if _ddos_guard_hit and downloaded_count == 0 and rc != 0:
                raise ExtractionError(
                    "SimpCity DDoS-Guard doğrulaması geçersiz (403 Forbidden): çerezlerinizin süresi dolmuş olabilir "
                    "(__ddg5_/__ddg8_/__ddg9_/__ddg10_ birkaç saatte yenilenir). Tarayıcıda simpcity.cr sayfasını açıp "
                    "cookies.txt dosyasını yeniden dışa aktarın; kalıcı çözüm için Programlar ve Siteler ayarında "
                    "SimpCity 'Cookies Dosya Yolu' alanına dosya yerine tarayıcı adını (örn. brave, firefox, chrome) yazın."
                )

        except ExtractionCancelled:
            raise
        except ExtractionError:
            raise
        except Exception as exc:
            raise ExtractionError(f"gallery-dl subprocess failed: {exc}") from exc
        finally:
            # Unregister from global tracker
            _unregister_proc(_uid, proc)

            # Signal the file watcher immediately and join with a short timeout;
            # the final sweep below handles any remaining files.
            _watcher_stop.set()
            watcher.join(timeout=1.5)

            # Final sweep: move any files the watcher missed (race condition between
            # gallery-dl writing its last files and watcher's 0.4s poll interval)
            if temp_dir.exists():
                for f in list(temp_dir.rglob("*")):
                    if not f.is_file():
                        continue
                    if re.search(r'\.f(?:dash-)?\w+\.(?:mp4|m4a|webm|mp3|mkv)$', f.name, re.IGNORECASE):
                        continue
                    if _is_temp_artifact(f):
                        continue
                    if str(f.resolve()) in _known_in_temp or not f.exists():
                        continue
                    try:
                        file_size = 0
                        try:
                            file_size = f.stat().st_size
                        except Exception:
                            pass
                        dest.mkdir(parents=True, exist_ok=True)
                        dst = dest / f.name
                        if dst.exists():
                            stem, suffix = f.stem, f.suffix
                            ctr = 1
                            while dst.exists():
                                dst = dest / f"{stem}_{ctr}{suffix}"
                                ctr += 1
                        shutil.move(str(f), str(dst))
                        kept_dst = dst
                        removed_new = False
                        if deduplicator is not None:
                            try:
                                dres = deduplicator.check_and_register(dst)
                                kept_dst = dres.kept_path
                                removed_new = dres.is_duplicate and dres.removed_path == dst
                            except Exception as dedup_exc:
                                logger.debug("Final sweep dedup failed for %s: %s", dst, dedup_exc)
                        if not removed_new:
                            last_file = str(kept_dst)
                            downloaded_count += 1
                            if file_size > 0:
                                with _speed_lock:
                                    _speed_window.append((time.monotonic(), file_size))
                            logger.debug("Final sweep moved: %s -> %s", f.name, dst)
                            if progress_hook:
                                try:
                                    progress_hook({
                                        "status": "finished",
                                        "filename": str(kept_dst),
                                        "file_size": file_size,
                                        "item_index": downloaded_count,
                                        "item_count": -1,
                                        "speed": _calc_speed(),
                                    })
                                except Exception:
                                    pass
                    except Exception as fsweep_err:
                        logger.debug("Final sweep move failed: %s", fsweep_err)

            # Clean up temp directory
            if temp_dir.exists():
                try:
                    shutil.rmtree(str(temp_dir), ignore_errors=True)
                    logger.debug("Cleaned up temp dir: %s", temp_dir)
                except Exception as rm_err:
                    logger.warning("Could not remove temp dir %s: %s", temp_dir, rm_err)

            # Clean up temp config file
            if cfg_path and os.path.exists(cfg_path):
                try:
                    os.unlink(cfg_path)
                except Exception:
                    pass

        try:
            files_after = set(os.listdir(dest)) if dest.exists() else set()
            actual_new = [f for f in (files_after - files_before) if not f.startswith(".") and f not in ("AppData", ".suylios_cdl_data", "Cache", "Configs")]
            if len(actual_new) > downloaded_count:
                downloaded_count = len(actual_new)
        except Exception:
            pass

        if progress_hook:
            try:
                progress_hook({
                    "status": "finished",
                    "filename": last_file or str(dest),
                    "item_index": downloaded_count,
                    "item_count": -1,
                    "speed": 0.0,
                })
            except Exception:
                pass

        return last_file or str(dest)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _title_from_url(url: str) -> str:
        from urllib.parse import urlparse, unquote
        parsed = urlparse(url)
        parts = [p for p in parsed.path.split("/") if p]
        if parts:
            name = unquote(parts[-1])
            if name.endswith(".html"):
                name = name[:-5]
            if name.endswith(".htm"):
                name = name[:-4]
            if "." in name and name.split(".")[-1].isdigit():
                name = name.rsplit(".", 1)[0]
            name = name.replace("-", " ").strip()
            return name
        return parsed.hostname or "gallery"
