"""
Suylios Downloader - Mega.nz Extractor.

Downloads single files, folders and collections (albums/sets) from Mega.nz.

Strategy:
  1. PRIMARY  – megadl CLI  (optional; used if present on PATH or inside bin/)
  2. FALLBACK – async-mega-py  (bundled pure-Python engine; works standalone on
                Windows/Linux without Python or external packages)

Supported URL formats:
  * https://mega.nz/file/HANDLE#KEY        – single encrypted file
  * https://mega.nz/folder/HANDLE#KEY      – shared folder
  * https://mega.nz/collection/HANDLE#KEY  – shared album / collection
  * https://mega.nz/#!HANDLE!KEY           – legacy v1 file URL
  * https://mega.nz/#F!HANDLE!KEY          – legacy v1 folder URL
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from src.extractors.base_extractor import (
    BaseExtractor,
    ExtractionError,
    ExtractionCancelled,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_FILE_PATTERN = re.compile(
    r"https?://(?:www\.)?mega\.(?:nz|co\.nz)/(?:file/"
    r"(?P<handle>[A-Za-z0-9_-]+)#(?P<key>[A-Za-z0-9_-]+)|#!(?P<v1_handle>[A-Za-z0-9_-]+)!(?P<v1_key>[A-Za-z0-9_-]+))",
    re.IGNORECASE,
)
_FOLDER_PATTERN = re.compile(
    r"https?://(?:www\.)?mega\.(?:nz|co\.nz)/(?:(?:folder|collection)/"
    r"(?P<handle>[A-Za-z0-9_-]+)(?:#(?P<key>[A-Za-z0-9_-]+))?|#F!(?P<v1_handle>[A-Za-z0-9_-]+)!(?P<v1_key>[A-Za-z0-9_-]+))",
    re.IGNORECASE,
)
_MEGA_PATTERN = re.compile(
    r"https?://(?:www\.)?mega\.(?:nz|co\.nz)/",
    re.IGNORECASE,
)

_MAX_RETRIES    = 3
_RETRY_BACKOFF  = 5   # seconds (multiplied per attempt)

# megadl progress line:  "Downloaded X.XX MB/Y.YY MB (ZZ.ZZ%) at ..."
_MEGADL_PROGRESS = re.compile(
    r"Downloaded\s+([\d.]+)\s+(\w+)/([\d.]+)\s+(\w+)\s+\(([\d.]+)%\)",
    re.IGNORECASE,
)

_UNIT_TO_BYTES = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}

# ---------------------------------------------------------------------------
# Mega.nz public folder decryption fix — applied directly in vault.py
# ---------------------------------------------------------------------------
# Root cause: MegaCore.deserialize_nodes calls vault.save_public_key(node_id, url_key)
# for EVERY node, putting url_key in _EXPORTED for all IDs.
#
# Then the original vault.__getitem__ does:
#   real_node_id = next(id for id in node.keys if id in _EXPORTED)
# For files in subfolders, node.keys = {"subfolder_id": enc1, "root_id": enc2}.
# "subfolder_id" is encountered first and is in _EXPORTED (with url_key), so it
# decrypts enc1 with url_key → WRONG (enc1 is encrypted with subfolder's internal key).
#
# Fix (in mega/vault.py):  use the LAST candidate key_id that is in _EXPORTED and
# is not equal to node.id. Mega orders keys as: self → parent → … → shared_root.
# The last non-self entry is always the shared root key_id, encrypted with url_key.
# This gives the correct decryption for all nodes regardless of nesting depth.

_MEGA_VAULT_PATCHED = False
_MEGA_METADATA_SHIMMED = False


def _ensure_mega_importable() -> None:
    """Prevent ``import mega`` from crashing in frozen PyInstaller builds
    when ``async-mega-py`` .dist-info metadata is absent."""
    global _MEGA_METADATA_SHIMMED
    if _MEGA_METADATA_SHIMMED:
        return
    try:
        import importlib.metadata as _md

        _orig_version = _md.version

        def _safe_version(dist_name: str) -> str:
            try:
                return _orig_version(dist_name)
            except _md.PackageNotFoundError:
                if str(dist_name).lower() == "async-mega-py":
                    return "3.0.0"
                raise

        _md.version = _safe_version
        _MEGA_METADATA_SHIMMED = True
    except Exception as exc:
        logger.debug("Could not install importlib.metadata shim for mega: %s", exc)


def _ensure_mega_vault_patched() -> None:
    """Apply the public subfolder decryption fix only on async-mega-py 2.x.

    async-mega-py 3.0.0+ implements ``MegaVault.get_keys`` natively and must
    not be overwritten with the legacy 2.x patch.
    """
    global _MEGA_VAULT_PATCHED
    _ensure_mega_importable()
    if _MEGA_VAULT_PATCHED:
        return
    try:
        import mega.vault as _mv
        if not hasattr(_mv.MegaVault, "get_keys"):
            from src.extractors.mega_vault_patched import MegaVault as _PatchedVault
            _mv.MegaVault.__getitem__ = _PatchedVault.__getitem__
        _MEGA_VAULT_PATCHED = True
    except Exception as exc:
        logger.debug("Could not patch mega.vault at runtime: %s", exc)


_ensure_mega_vault_patched()


# ---------------------------------------------------------------------------
# Helper: async → sync bridge
# ---------------------------------------------------------------------------

def _run_async(coro):
    """Run an asyncio coroutine safely from any thread."""
    import asyncio
    result    = [None]
    exc_holder = [None]

    def _thread():
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        try:
            result[0] = new_loop.run_until_complete(coro)
        except Exception as e:
            exc_holder[0] = e
        finally:
            new_loop.close()

    t = threading.Thread(target=_thread, daemon=True)
    t.start()
    t.join()
    if exc_holder[0]:
        raise exc_holder[0]
    return result[0]


# ---------------------------------------------------------------------------
# Helper: megadl availability
# ---------------------------------------------------------------------------

def _megadl_path() -> Optional[str]:
    import sys
    exe_name = "megadl.exe" if os.name == "nt" else "megadl"
    candidates = [
        Path(__file__).resolve().parent.parent.parent / "bin" / exe_name,
    ]
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.insert(0, Path(meipass) / "bin" / exe_name)
        candidates.insert(0, Path(sys.executable).resolve().parent / "bin" / exe_name)
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which("megadl")


def _to_bytes(value: float, unit: str) -> int:
    return int(value * _UNIT_TO_BYTES.get(unit.upper(), 1))


# ---------------------------------------------------------------------------
# Extractor class
# ---------------------------------------------------------------------------

class MegaExtractor(BaseExtractor):
    """Mega.nz file, folder and collection extractor."""

    # ------------------------------------------------------------------
    # Capability
    # ------------------------------------------------------------------

    @staticmethod
    def can_handle(url: str) -> bool:
        u = url.lower()
        return bool(_MEGA_PATTERN.match(u)) and (
            "/file/" in u or "/folder/" in u or "/collection/" in u or "#!" in u or "#f!" in u
        )

    # ------------------------------------------------------------------
    # Information extraction
    # ------------------------------------------------------------------

    def extract_info(self, url: str) -> dict[str, Any]:
        url = _normalise_url(url)

        # --- megadl path: use it for metadata too if available ---
        if _megadl_path():
            return self._megadl_extract_info(url)

        # --- fallback: async-mega-py ---
        try:
            return _run_async(self._async_extract_info(url))
        except ExtractionError:
            raise
        except Exception as exc:
            raise ExtractionError(_friendly_error(exc)) from exc

    def _megadl_extract_info(self, url: str) -> dict[str, Any]:
        """Return minimal metadata via megadl --print-names (fast, no download)."""
        is_collection = "/collection/" in url.lower()
        is_folder     = "/folder/" in url.lower() or is_collection
        is_file       = "/file/" in url.lower()

        # For a file we can get info from async-mega-py as well (no megadl needed)
        if is_file and not _megadl_path():
            return _run_async(self._async_extract_info(url))

        # Use megadl --print-names with speed limit 1 KB/s – just grab filenames
        try:
            proc = subprocess.run(
                [_megadl_path(), "--no-progress", "--print-names",
                 "--limit-speed=1", url],
                capture_output=True, text=True, timeout=30,
            )
            raw = (proc.stdout + proc.stderr).strip()
        except subprocess.TimeoutExpired:
            raw = ""

        # Parse filenames from output (megadl prints them before actual download)
        filenames = [
            line.strip() for line in raw.splitlines()
            if line.strip()
            and not line.lower().startswith(("error", "warning", "downloaded", "transferring"))
        ]

        if not filenames and is_file:
            # Single file – derive name from URL
            filenames = [url.split("/")[-1].split("#")[0] or "mega_file"]

        title = filenames[0] if filenames else url.split("/")[-1].split("#")[0]

        if is_folder or is_collection:
            items = [{"title": f, "url": url, "duration": None, "thumbnail": None}
                     for f in filenames]
            return {
                "title": title,
                "thumbnail": _mega_favicon(),
                "duration": None,
                "formats": [],
                "is_playlist": True,
                "playlist_items": items,
            }

        ext = Path(filenames[0]).suffix.lstrip(".") if filenames else "bin"
        return {
            "title": title,
            "thumbnail": _mega_favicon(),
            "duration": None,
            "formats": [{"format_id": "original", "ext": ext,
                          "quality": "original", "filesize": 0}],
            "is_playlist": False,
            "playlist_items": [],
        }

    async def _async_extract_info(self, url: str) -> dict[str, Any]:
        _ensure_mega_vault_patched()
        from mega.client import MegaNzClient

        if _FILE_PATTERN.match(url):
            return await self._async_file_info(url)
        return await self._async_folder_info(url)

    async def _async_file_info(self, url: str) -> dict[str, Any]:
        _ensure_mega_vault_patched()
        from mega.client import MegaNzClient
        handle, key = MegaNzClient.parse_file_url(url)
        async with MegaNzClient() as m:
            await m.login()
            info = await m.get_public_file_info(handle, key)
        name = getattr(info, "name", str(handle))
        size = getattr(info, "size", 0)
        ext  = Path(name).suffix.lstrip(".") or "bin"
        return {
            "title": name,
            "thumbnail": _mega_favicon(),
            "duration": None,
            "formats": [{"format_id": "original", "ext": ext,
                          "quality": "original", "filesize": size}],
            "is_playlist": False,
            "playlist_items": [],
        }

    async def _async_folder_info(self, url: str) -> dict[str, Any]:
        _ensure_mega_vault_patched()
        from mega.client import MegaNzClient
        url = url.replace("/collection/", "/folder/")
        handle, key, _ = MegaNzClient.parse_folder_url(url)
        async with MegaNzClient() as m:
            await m.login()
            fs = await m.get_public_filesystem(handle, key)

        folder_name = getattr(getattr(fs, "root", None), "name", handle) or handle
        items = _collect_files(getattr(fs, "root", None))

        return {
            "title": folder_name,
            "thumbnail": _mega_favicon(),
            "duration": None,
            "formats": [],
            "is_playlist": True,
            "playlist_items": [
                {"title": f["name"], "url": url,
                 "duration": None, "thumbnail": None,
                 "filesize": f["size"]}
                for f in items
            ],
        }

    # ------------------------------------------------------------------
    # Download
    # ------------------------------------------------------------------

    def download(
        self,
        url: str,
        output_path: str,
        format_id: str = "best",
        progress_hook: Optional[Callable[[dict[str, Any]], None]] = None,
        **kwargs: Any,
    ) -> str:
        cancel_event = kwargs.get("cancel_event")
        url = _normalise_url(url)
        last_exc: Optional[Exception] = None

        for attempt in range(1, _MAX_RETRIES + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise ExtractionCancelled("İndirme iptal edildi.")
            try:
                if _megadl_path():
                    return self._megadl_download(url, output_path, progress_hook, cancel_event=cancel_event)
                return _run_async(
                    self._async_download(url, output_path, progress_hook, cancel_event=cancel_event)
                )
            except (ExtractionError, ExtractionCancelled):
                raise
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise ExtractionCancelled("İndirme iptal edildi.") from exc
                last_exc = exc
                if attempt < _MAX_RETRIES:
                    wait = _RETRY_BACKOFF * attempt
                    logger.warning(
                        "Mega download attempt %d/%d failed (%s), retrying in %ds…",
                        attempt, _MAX_RETRIES, exc, wait,
                    )
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=wait):
                            raise ExtractionCancelled("İndirme iptal edildi.")
                    else:
                        time.sleep(wait)

        msg = (
            f"Mega download failed after {_MAX_RETRIES} attempts: {last_exc}\n\n"
            + _install_hint(url)
        )
        raise ExtractionError(msg) from last_exc

    # ------------------------------------------------------------------
    # megadl backend
    # ------------------------------------------------------------------

    def _megadl_download(
        self,
        url: str,
        output_path: str,
        progress_hook: Optional[Callable[[dict[str, Any]], None]],
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        out_dir = Path(output_path)
        out_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            _megadl_path(),
            "--path", str(out_dir),
            "--no-progress",    # raw output – we parse it ourselves
            "--print-names",    # emit filenames as they complete
            url,
        ]
        logger.info("Mega: running %s", " ".join(cmd))

        if progress_hook:
            progress_hook({"status": "downloading", "filename": str(out_dir)})

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        stop_watch = threading.Event()
        if cancel_event is not None:
            def _watch_cancel() -> None:
                while not stop_watch.is_set() and proc.poll() is None:
                    if cancel_event.is_set():
                        try:
                            proc.terminate()
                            proc.wait(timeout=2)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        break
                    stop_watch.wait(timeout=0.25)
            threading.Thread(target=_watch_cancel, daemon=True).start()

        downloaded_path = str(out_dir)
        last_filename   = ""
        total_bytes     = 0
        done_bytes      = 0

        try:
            for raw_line in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    raise ExtractionCancelled("Mega indirme iptal edildi.")
                line = raw_line.strip()
                if not line:
                    continue
                logger.debug("megadl: %s", line)

                # Progress line
                m = _MEGADL_PROGRESS.search(line)
                if m:
                    done_val  = float(m.group(1))
                    done_unit = m.group(2)
                    tot_val   = float(m.group(3))
                    tot_unit  = m.group(4)
                    pct       = float(m.group(5))
                    done_bytes  = _to_bytes(done_val, done_unit)
                    total_bytes = _to_bytes(tot_val,  tot_unit)
                    if progress_hook:
                        progress_hook({
                            "status": "downloading",
                            "downloaded_bytes": done_bytes,
                            "total_bytes": total_bytes,
                            "filename": last_filename or str(out_dir),
                        })
                    continue

                # Filename line (printed after each file completes)
                if line and not line.lower().startswith(("error", "warning", "downloaded")):
                    candidate = out_dir / line
                    if candidate.exists():
                        last_filename   = str(candidate)
                        downloaded_path = last_filename
                        if progress_hook:
                            progress_hook({
                                "status": "downloading",
                                "filename": last_filename,
                                "downloaded_bytes": 0,
                                "total_bytes": 0,
                            })

                # Error lines
                if "error" in line.lower():
                    logger.warning("megadl output: %s", line)
                    if "not found" in line.lower() or "no such" in line.lower():
                        raise ExtractionError(
                            "Bu Mega linki bulunamadı veya süresi dolmuş.\n"
                            "Linkin hâlâ geçerli olduğunu kontrol edin."
                        )
                    if "quota" in line.lower() or "transfer" in line.lower():
                        raise ExtractionError(
                            "Mega indirme kotası aşıldı. "
                            "Bir süre bekleyin veya Mega hesabı kullanın."
                        )

            proc.wait()
            rc = proc.returncode
            if cancel_event is not None and cancel_event.is_set():
                raise ExtractionCancelled("Mega indirme iptal edildi.")
        finally:
            stop_watch.set()

        if rc != 0:
            raise ExtractionError(
                f"megadl başarısız oldu (exit code {rc}). "
                + _install_hint(url)
            )

        if progress_hook:
            progress_hook({"status": "finished", "filename": downloaded_path})

        return downloaded_path

    # ------------------------------------------------------------------
    # async-mega-py backend (file / folder only)
    # ------------------------------------------------------------------

    async def _async_download(
        self,
        url: str,
        output_path: str,
        progress_hook: Optional[Callable[[dict[str, Any]], None]],
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        import contextlib
        _ensure_mega_vault_patched()
        from mega.client import MegaNzClient

        # async-mega-py only understands /folder/ — rewrite /collection/ if megadl wasn't used
        url = url.replace("/collection/", "/folder/")

        out_dir = Path(output_path)
        out_dir.mkdir(parents=True, exist_ok=True)

        if progress_hook:
            progress_hook({"status": "downloading", "status_detail": "", "filename": str(out_dir)})

        @contextlib.contextmanager
        def _mega_progress_ctx(total_expected: int = 0, label: str = ""):
            token = None
            factory_var = None
            try:
                from mega import progress as _mp
                factory_var = getattr(_mp, "_PROGRESS_HOOK_FACTORY", None)
                if factory_var is None:
                    yield
                    return

                state = {
                    "done": 0,
                    "total": int(total_expected or 0),
                    "start": time.monotonic(),
                    "last_emit": 0.0,
                    "label": label,
                }

                def _factory(description: str, total: float, kind: str):
                    if total and float(total) > 0:
                        state["total"] = int(total)
                    if description:
                        state["label"] = str(description)

                    class _HookCtx:
                        def __enter__(self_ctx):
                            def _on_bytes(delta: float) -> None:
                                if cancel_event is not None and cancel_event.is_set():
                                    raise ExtractionCancelled("İndirme iptal edildi.")
                                state["done"] += max(0, int(delta or 0))
                                now = time.monotonic()
                                if progress_hook and (now - state["last_emit"] >= 0.15):
                                    state["last_emit"] = now
                                    elapsed = max(now - state["start"], 0.1)
                                    speed = state["done"] / elapsed
                                    tot = state["total"]
                                    eta = int((tot - state["done"]) / speed) if speed > 0 and tot > state["done"] else 0
                                    progress_hook({
                                        "status": "downloading",
                                        "status_detail": "",
                                        "downloaded_bytes": state["done"],
                                        "total_bytes": tot,
                                        "speed": speed,
                                        "eta": eta,
                                        "filename": state["label"] or str(out_dir),
                                    })
                            return _on_bytes

                        def __exit__(self_ctx, exc_type, exc_val, exc_tb):
                            return False

                    return _HookCtx()

                token = factory_var.set(_factory)
                yield
            except (ExtractionCancelled, ExtractionError):
                raise
            except Exception as p_exc:
                logger.debug("Mega progress hook unavailable: %s", p_exc)
                yield
            finally:
                if factory_var is not None and token is not None:
                    try:
                        factory_var.reset(token)
                    except Exception:
                        pass

        if _FILE_PATTERN.match(url):
            handle, key = MegaNzClient.parse_file_url(url)
            async with MegaNzClient() as m:
                await m.login()
                with _mega_progress_ctx(label=handle):
                    dest = await m.download_public_file(handle, key, out_dir)
            dest_path = str(dest) if dest else str(out_dir)
        else:
            handle, key, subfolder_id = MegaNzClient.parse_folder_url(url)
            async with MegaNzClient() as m:
                await m.login()

                # Klasör adını güvenli şekilde al
                try:
                    fs = await m.get_public_filesystem(handle, key)
                    root = getattr(fs, "root", None)
                    root_attrs = getattr(root, "attributes", None) if root else None
                    folder_name = getattr(root_attrs, "name", None) or handle
                except Exception:
                    folder_name = handle

                dest_folder = out_dir / _safe_filename(str(folder_name))
                dest_folder.mkdir(parents=True, exist_ok=True)

                # download_public_folder ile indir; root_id ile subfolder filtresi uygula
                try:
                    with _mega_progress_ctx(label=str(folder_name)):
                        results = await m.download_public_folder(
                            handle, key, dest_folder, root_id=subfolder_id
                        )
                    # DownloadResults: .success (dict) ve .fails (dict)
                    success_map = getattr(results, "success", {}) or {}
                    fail_map    = getattr(results, "fails",   {}) or {}

                    if fail_map:
                        logger.warning(
                            "Mega klasör indirmesi %d başarılı, %d başarısız dosya içeriyor.",
                            len(success_map), len(fail_map),
                        )
                        for node_id, exc in list(fail_map.items())[:5]:
                            logger.debug("  Başarısız node %s: %s", node_id, exc)

                    # Hiç dosya indirilemediyse
                    if not success_map and fail_map:
                        sample_err = str(next(iter(fail_map.values()), ""))
                        raise ExtractionError(
                            f"Mega klasör indirmesi başarısız oldu ({len(fail_map)} dosya). "
                            f"{_friendly_error(Exception(sample_err)) if sample_err else 'Klasörün şifresi çözülemedi veya erişim engellendi.'}"
                        )
                except (ExtractionError, ExtractionCancelled):
                    raise
                except Exception as dl_exc:
                    raise

            dest_path = str(dest_folder)

        if progress_hook:
            progress_hook({"status": "finished", "status_detail": "", "filename": dest_path})

        return dest_path



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _normalise_url(url: str) -> str:
    """Keep the original URL intact — megadl handles /collection/ natively."""
    return url


def _safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return name.strip(". ") or "Mega_Download"


def _mega_favicon() -> str:
    return "https://www.google.com/s2/favicons?domain=mega.nz&sz=128"


def _friendly_error(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "enoent" in low or "not found" in low or "eaccess" in low:
        return (
            "Bu Mega linki bulunamadı, silinmiş veya süresi dolmuş. "
            "Linkin hâlâ geçerli olduğunu kontrol edin."
        )
    if "quota" in low or "overquota" in low or "509" in low:
        return "Mega günlük indirme kotası aşıldı. Bir süre bekleyin veya VPN ile tekrar deneyin."
    if "decrypt" in low or "mac" in low or "padding" in low:
        return "Mega dosya şifresi çözülemedi. Linkin eksik veya hatalı kopyalanmadığından emin olun."
    return f"Mega hatası: {msg}"


def _install_hint(url: str) -> str:
    if os.name == "nt":
        if "/collection/" in url.lower():
            return (
                "Bu Mega Collection (albüm) bağlantısı şu anda çözümlenemedi. "
                "Linkin geçerli olduğunu ve /file/ veya /folder/ bağlantısı olarak erişilebilir olduğunu kontrol edin."
            )
        return (
            "Mega bağlantısı indirilemedi. Linkin geçerliliğini, internet bağlantınızı veya Mega kotasını kontrol edin."
        )
    if "/collection/" in url.lower():
        return (
            "Mega Collection (albüm) bağlantısı çözümlenemedi. Linki kontrol edin "
            "veya Linux'ta ek uyumluluk için megatools paketini kurabilirsiniz (örn. sudo dnf install megatools / sudo apt install megatools)."
        )
    return (
        "Mega bağlantısı indirilemedi. Linkin geçerliliğini veya kotayı kontrol edin."
    )


def _collect_files(node, _prefix: str = "") -> list[dict[str, Any]]:
    """Recursively collect file nodes from async-mega-py FileSystem tree."""
    results: list[dict[str, Any]] = []
    if node is None:
        return results

    node_type = getattr(node, "type", None) or getattr(node, "kind", None)
    children  = getattr(node, "children", []) or []

    if node_type == 0 or (not children and getattr(node, "name", None)):
        results.append({
            "name": getattr(node, "name", ""),
            "size": getattr(node, "size", 0),
        })
    else:
        for child in children:
            results.extend(_collect_files(child))

    return results
