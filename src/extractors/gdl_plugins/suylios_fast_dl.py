# -*- coding: utf-8 -*-
"""Suylios Downloader - gallery-dl Rust Segmented Transfer Plugin.

Monkey-patches ``gallery_dl.downloader.http.HttpDownloader._download_impl`` so
large video/archive files (e.g. SimpCity CDN MP4s) automatically use the native
Rust ``suylios-engine`` multi-connection zero-merge downloader while small
images stay on gallery-dl's persistent HTTP session.

On any failure, non-zero exit, or unexpected HTML payload, cleanly removes
temporary artifacts and delegates to gallery-dl's original HTTP downloader.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

logger = logging.getLogger("suylios.plugin.fast_dl")

_LARGE_MEDIA_EXTS = frozenset({
    "mp4", "m4v", "webm", "mov", "mkv", "avi", "flv", "ts",
    "zip", "rar", "7z", "tar", "gz", "iso",
})

_orig_download_impl = None
_PATCHED = False


def _resolve_ext(url: str, pathfmt) -> str:
    ext = str(getattr(pathfmt, "extension", "") or "").lower().lstrip(".")
    if ext:
        return ext
    try:
        path = urllib.parse.urlparse(url).path
        suffix = Path(path).suffix.lower().lstrip(".")
        if suffix:
            return suffix
    except Exception:
        pass
    return ""


_STRIP_HEADERS = frozenset({
    "content-type",
    "content-length",
    "accept-encoding",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "sec-fetch-site",
    "x-requested-with",
    "host",
    "connection",
})

_RATE_LIMITED_CDN_KEYWORDS = ("cdn.cr", "bunkr", "scdn.st", "turbocdn.st")


def _origin_of(raw_url: str) -> str:
    try:
        p = urllib.parse.urlparse(raw_url)
        if p.scheme and p.netloc:
            return f"{p.scheme.lower()}://{p.netloc.lower()}"
    except Exception:
        pass
    return ""


def _resolve_max_host_conns(url: str, conns: int) -> int:
    low = (url or "").lower()
    if any(kw in low for kw in _RATE_LIMITED_CDN_KEYWORDS):
        return min(conns, 4)
    return 0


def _run_orig_and_cleanup_failed_part(downloader, url: str, pathfmt):
    res = _orig_download_impl(downloader, url, pathfmt)
    if not res:
        temppath = getattr(pathfmt, "temppath", "") or ""
        if temppath and temppath.lower().endswith(".part"):
            try:
                p = Path(temppath)
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
    return res


def _build_headers(downloader, url: str, kwdict: dict) -> dict[str, str]:
    merged: dict[str, str] = {}

    session = getattr(downloader, "session", None)
    if session is not None:
        for k, v in (getattr(session, "headers", None) or {}).items():
            if v is not None:
                merged[str(k)] = str(v)

    for k, v in (getattr(downloader, "headers", None) or {}).items():
        if v is not None:
            merged[str(k)] = str(v)

    for k, v in (kwdict.get("_http_headers") or {}).items():
        if v is not None:
            merged[str(k)] = str(v)

    # Strip API-only / hop-by-hop / compression headers that break or stall CDN GET requests
    cleaned: dict[str, str] = {
        k: v for k, v in merged.items()
        if k.lower() not in _STRIP_HEADERS
    }

    # Drop Origin if it disagrees with Referer (e.g. forum Origin leaked onto CDN Referer)
    referer_key = next((k for k in cleaned if k.lower() == "referer"), None)
    origin_key = next((k for k in cleaned if k.lower() == "origin"), None)
    if referer_key and origin_key:
        ref_origin = _origin_of(cleaned[referer_key])
        cur_origin = _origin_of(cleaned[origin_key])
        if ref_origin and cur_origin and ref_origin != cur_origin:
            cleaned.pop(origin_key, None)

    merged = cleaned

    has_cookie = any(k.lower() == "cookie" for k in merged)
    if not has_cookie and session is not None:
        jar = getattr(session, "cookies", None)
        if jar is not None:
            try:
                import requests.cookies

                req = urllib.request.Request(url, headers=merged)
                cookie_hdr = requests.cookies.get_cookie_header(jar, req)
                if cookie_hdr:
                    merged["Cookie"] = cookie_hdr
            except Exception:
                try:
                    req = urllib.request.Request(url)
                    jar.add_cookie_header(req)
                    cookie_hdr = req.get_header("Cookie")
                    if cookie_hdr:
                        merged["Cookie"] = cookie_hdr
                except Exception:
                    pass

    return merged


def _cleanup_rust_temps(target: Path) -> None:
    for p in (
        target,
        Path(str(target) + ".downloading"),
        Path(str(target) + ".suylios-part"),
        Path(str(target) + ".suylios-part.meta"),
    ):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _looks_like_html_error(target: Path, ext: str) -> bool:
    if ext in ("html", "htm"):
        return False
    try:
        sz = target.stat().st_size
        if sz == 0:
            return True
        if sz < 65536:
            with open(target, "rb") as fh:
                head = fh.read(512).lstrip().lower()
            if head.startswith((b"<!doctype html", b"<html")):
                return True
    except OSError:
        return True
    return False


def _should_intercept(downloader, url: str, pathfmt, kwdict: dict) -> tuple[bool, str, str]:
    rust_bin = os.environ.get("SUYLIOS_RUST_ENGINE", "").strip()
    if os.environ.get("SUYLIOS_SEGMENTED", "0") != "1":
        return False, "", ""
    if not rust_bin or not os.path.isfile(rust_bin) or not os.access(rust_bin, os.X_OK):
        return False, "", ""
    if getattr(downloader, "metadata", False):
        return False, "", ""
    if kwdict.get("_http_data") is not None:
        return False, "", ""
    method = str(kwdict.get("_http_method") or "GET").upper()
    if method != "GET":
        return False, "", ""
    if not url or not url.startswith(("http://", "https://")):
        return False, "", ""
    temppath = getattr(pathfmt, "temppath", "") or ""
    if not temppath:
        return False, "", ""
    ext = _resolve_ext(url, pathfmt)
    if ext not in _LARGE_MEDIA_EXTS:
        return False, "", ""
    return True, rust_bin, ext


def _suylios_download_impl(self, url, pathfmt):
    kwdict = getattr(pathfmt, "kwdict", None) or {}
    ok, rust_bin, ext = _should_intercept(self, url, pathfmt, kwdict)
    if not ok:
        return _run_orig_and_cleanup_failed_part(self, url, pathfmt)

    orig_temppath = Path(pathfmt.temppath)
    rust_target = Path(str(orig_temppath) + ".suylios-tmp")

    try:
        orig_temppath.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return _run_orig_and_cleanup_failed_part(self, url, pathfmt)

    try:
        conns = max(2, min(32, int(os.environ.get("SUYLIOS_SEG_CONNS", "8") or 8)))
    except ValueError:
        conns = 8
    mode = str(os.environ.get("SUYLIOS_SEG_MODE", "adaptive") or "adaptive").strip().lower()
    try:
        speed_limit = max(0, int(os.environ.get("SUYLIOS_SPEED_LIMIT", "0") or 0))
    except ValueError:
        speed_limit = 0
    proxy = str(os.environ.get("SUYLIOS_PROXY", "") or "")

    headers = _build_headers(self, url, kwdict)
    payload = {
        "url": url,
        "output_path": str(rust_target),
        "headers": headers,
        "proxy": proxy,
        "segmented_download": True,
        "segmented_connections": conns,
        "segmented_mode": mode,
        "speed_limit_bps": speed_limit,
        "known_size": 0,
        "resumable": None,
        "max_host_conns": _resolve_max_host_conns(url, conns),
        "display_name": os.path.basename(str(orig_temppath)),
        "item_index": 0,
        "item_count": 0,
    }

    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = None
    last_detail = ""
    try:
        from gallery_dl import job as gdl_job

        proc = subprocess.Popen(
            [rust_bin, "download", json.dumps(payload, ensure_ascii=False)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=cflags,
        )

        if proc.stdout:
            for raw_line in proc.stdout:
                if getattr(gdl_job.FLAGS, "DOWNLOAD", None) is not None:
                    try:
                        if proc.stdin:
                            proc.stdin.write('{"cmd":"cancel"}\n')
                            proc.stdin.flush()
                    except Exception:
                        pass
                    proc.terminate()
                    _cleanup_rust_temps(rust_target)
                    return gdl_job.FLAGS.process("DOWNLOAD")

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue

                detail = str(msg.get("status_detail") or "").strip()
                if detail and detail != last_detail:
                    last_detail = detail
                    sys.stdout.write(f"[suylios-rust] {detail}\n")
                    sys.stdout.flush()

        rc = proc.wait(timeout=10)
        if rc == 0 and rust_target.is_file() and not _looks_like_html_error(rust_target, ext):
            sz = rust_target.stat().st_size
            if (getattr(self, "minsize", 0) and sz < self.minsize) or (
                getattr(self, "maxsize", 0) and sz > self.maxsize
            ):
                _cleanup_rust_temps(rust_target)
                return _run_orig_and_cleanup_failed_part(self, url, pathfmt)

            os.replace(str(rust_target), str(orig_temppath))
            _cleanup_rust_temps(rust_target)
            if getattr(self, "mtime", False):
                kwdict["_mtime_http"] = None
            return True
    except Exception as exc:
        logger.debug("suylios-engine plugin fallback for %s: %s", url, exc)
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    _cleanup_rust_temps(rust_target)
    return _run_orig_and_cleanup_failed_part(self, url, pathfmt)


def _install_patch() -> None:
    global _orig_download_impl, _PATCHED
    if _PATCHED:
        return
    try:
        from gallery_dl.downloader import http as gdl_http

        _orig_download_impl = gdl_http.HttpDownloader._download_impl
        gdl_http.HttpDownloader._download_impl = _suylios_download_impl
        _PATCHED = True
    except Exception as exc:
        logger.debug("Could not install suylios_fast_dl patch: %s", exc)


_install_patch()
