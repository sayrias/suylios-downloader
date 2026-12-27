"""
Suylios Downloader - Cloud & File Host Extractor.

Supports public files and folders from:
  - Mail.ru Cloud (cloud.mail.ru)
  - Yandex Disk (disk.yandex.ru / .com / .com.tr / yadi.sk)
  - MediaFire (mediafire.com)
  - Dropbox (dropbox.com / dl.dropboxusercontent.com)
  - Google Drive (drive.google.com)
  - BuzzHeavier (buzzheavier.com / bzzhr.co / fuckingfast.net)
  - KrakenFiles (krakenfiles.com)
  - Workupload (workupload.com)
  - Catbox / Litterbox (files.catbox.moe / litter.catbox.moe)

Downloads flow through ``fast_downloader.download_file_fast``, which
automatically uses the native Rust ``suylios-engine`` segmented transfer core.
"""

from __future__ import annotations

import base64
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

from src.config import config
from src.extractors.base_extractor import (
    BaseExtractor,
    ExtractionCancelled,
    ExtractionError,
    PasswordRequiredError,
)

logger = logging.getLogger("suylios.extractor.cloud_host")

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CACHE_TTL_SECS = 300.0
_CACHE_LOCK = threading.Lock()
_INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_MAILRU_DOMAINS = ("cloud.mail.ru",)
_YANDEX_DOMAINS = ("disk.yandex.ru", "disk.yandex.com", "disk.yandex.com.tr", "yadi.sk")
_MEDIAFIRE_DOMAINS = ("mediafire.com",)
_DROPBOX_DOMAINS = ("dropbox.com", "dl.dropboxusercontent.com")
_GDRIVE_DOMAINS = ("drive.google.com",)
_BUZZHEAVIER_DOMAINS = ("buzzheavier.com", "bzzhr.co", "fuckingfast.net")
_KRAKEN_DOMAINS = ("krakenfiles.com",)
_WORKUPLOAD_DOMAINS = ("workupload.com",)
_CATBOX_DOMAINS = ("files.catbox.moe", "litter.catbox.moe")

_ALL_DOMAINS = (
    _MAILRU_DOMAINS
    + _YANDEX_DOMAINS
    + _MEDIAFIRE_DOMAINS
    + _DROPBOX_DOMAINS
    + _GDRIVE_DOMAINS
    + _BUZZHEAVIER_DOMAINS
    + _KRAKEN_DOMAINS
    + _WORKUPLOAD_DOMAINS
    + _CATBOX_DOMAINS
)


def _hostname(url: str) -> str:
    try:
        return (urlparse(str(url or "").strip()).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith(f".{d}") for d in domains)


def _safe_segment(name: str, fallback: str = "file") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "")).strip(" .")
    if cleaned in ("", ".", ".."):
        return fallback
    return cleaned[:160]


def _safe_rel_path(rel_path: str, fallback_name: str = "download") -> Path:
    parts = [p for p in re.split(r"[/\\]+", str(rel_path or "")) if p and p not in (".", "..")]
    if not parts:
        return Path(_safe_segment(fallback_name, "download"))
    return Path(*(_safe_segment(p, "item") for p in parts))


def _filename_from_cd(header_val: str) -> str:
    if not header_val:
        return ""
    m_star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)", header_val)
    if m_star:
        return unquote(m_star.group(1).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)', header_val)
    if m:
        return unquote((m.group(1) or m.group(2) or "").strip())
    return ""


def _favicon(host: str) -> str:
    return f"https://www.google.com/s2/favicons?domain={host}&sz=128"


def _parse_mailru_weblink(url: str) -> str:
    parsed = urlparse(url)
    path = unquote(parsed.path or "").strip("/")
    m = re.match(r"public/(.+)", path, re.IGNORECASE)
    if not m:
        raise ExtractionError("Geçersiz cloud.mail.ru paylaşım bağlantısı.")
    return m.group(1).strip("/")


def _parse_mediafire_folder_key(url: str) -> str:
    m = re.search(r"/folder/([A-Za-z0-9]+)", url, re.IGNORECASE)
    return m.group(1) if m else ""


def _parse_gdrive_file_id(url: str) -> str:
    parsed = urlparse(url)
    m = re.search(r"/file/d/([A-Za-z0-9_-]+)", parsed.path)
    if m:
        return m.group(1)
    qs = dict(parse_qsl(parsed.query))
    if qs.get("id"):
        return qs["id"]
    m_d = re.search(r"/d/([A-Za-z0-9_-]+)", parsed.path)
    return m_d.group(1) if m_d else ""


def _rewrite_dropbox_dl_url(url: str) -> str:
    parsed = urlparse(url)
    if "dl.dropboxusercontent.com" in (parsed.hostname or "").lower():
        return url
    qs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k not in ("dl", "raw")]
    qs.append(("dl", "1"))
    return urlunparse(parsed._replace(query=urlencode(qs)))


def _decode_mediafire_html(html: str, page_url: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    btn = soup.select_one("a#downloadButton")
    if btn:
        scrambled = btn.get("data-scrambled-url")
        if scrambled:
            try:
                decoded = base64.b64decode(scrambled).decode("utf-8", errors="ignore").strip()
                if decoded.startswith(("http://", "https://")):
                    title = ""
                    t_el = soup.select_one(".dl-btn-label") or soup.select_one(".promoDownloadName .dl-btn-label")
                    if t_el:
                        title = t_el.get("title") or t_el.get_text(strip=True)
                    return decoded, title or Path(urlparse(decoded).path).name
            except Exception:
                pass
        href = (btn.get("href") or "").strip()
        if href.startswith(("http://", "https://")):
            title = ""
            t_el = soup.select_one(".dl-btn-label")
            if t_el:
                title = t_el.get("title") or t_el.get_text(strip=True)
            return href, title or Path(urlparse(href).path).name

    m = re.search(r'href="(https?://download\d+\.mediafire\.com/[^"]+)"', html)
    if m:
        dl_url = m.group(1)
        return dl_url, unquote(Path(urlparse(dl_url).path).name)

    raise ExtractionError(f"MediaFire indirme bağlantısı bulunamadı: {page_url}")


def _extract_kraken_token(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    inp = soup.select_one('input[name="token"]')
    if inp and inp.get("value"):
        return str(inp.get("value")).strip()
    m = re.search(r'name=["\']token["\'][^>]*value=["\']([^"\']+)["\']', html)
    return m.group(1).strip() if m else ""


def _extract_workupload_id(url: str) -> str:
    m = re.search(r"workupload\.com/(?:file|start|archive)/([A-Za-z0-9]+)", url, re.IGNORECASE)
    return m.group(1) if m else ""


class CloudHostExtractor(BaseExtractor):
    """Unified extractor for Mail.ru Cloud, Yandex Disk, MediaFire, Dropbox,
    Google Drive, BuzzHeavier, KrakenFiles, Workupload, and Catbox."""

    def __init__(self) -> None:
        self._task_quality = "best"
        self._task_url = ""
        self._task_password = ""
        self._site_settings: dict[str, Any] = {}
        self._app_proxy = ""

    @staticmethod
    def can_handle(url: str) -> bool:
        host = _hostname(url)
        if not host:
            return False
        return _host_matches(host, _ALL_DOMAINS)

    def _make_session(self) -> requests.Session:
        sess = requests.Session()
        sess.headers.update({"User-Agent": _UA})
        proxy = str(getattr(self, "_app_proxy", "") or config.get_effective_proxy() or "").strip()
        if proxy:
            sess.proxies.update({"http": proxy, "https": proxy})
        return sess

    def _resolve_cached(self, url: str) -> dict[str, Any]:
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _INFO_CACHE.get(url)
            if cached and (now - cached[0]) < _CACHE_TTL_SECS:
                return cached[1]
        data = self._resolve(url)
        with _CACHE_LOCK:
            _INFO_CACHE[url] = (now, data)
            if len(_INFO_CACHE) > 200:
                oldest = sorted(_INFO_CACHE.items(), key=lambda kv: kv[1][0])[:50]
                for k, _ in oldest:
                    _INFO_CACHE.pop(k, None)
        return data

    def _resolve(self, url: str) -> dict[str, Any]:
        host = _hostname(url)
        with self._make_session() as sess:
            if _host_matches(host, _MAILRU_DOMAINS):
                return self._resolve_mailru(sess, url)
            if _host_matches(host, _YANDEX_DOMAINS):
                return self._resolve_yandex(sess, url)
            if _host_matches(host, _MEDIAFIRE_DOMAINS):
                return self._resolve_mediafire(sess, url)
            if _host_matches(host, _DROPBOX_DOMAINS):
                return self._resolve_dropbox(sess, url)
            if _host_matches(host, _GDRIVE_DOMAINS):
                return self._resolve_gdrive(sess, url)
            if _host_matches(host, _BUZZHEAVIER_DOMAINS):
                return self._resolve_buzzheavier(sess, url)
            if _host_matches(host, _KRAKEN_DOMAINS):
                return self._resolve_krakenfiles(sess, url)
            if _host_matches(host, _WORKUPLOAD_DOMAINS):
                return self._resolve_workupload(sess, url)
            if _host_matches(host, _CATBOX_DOMAINS):
                return self._resolve_catbox(url)
        raise ExtractionError(f"Desteklenmeyen bulut bağlantısı: {url}")

    # ------------------------------------------------------------------
    # Provider resolvers
    # ------------------------------------------------------------------

    def _resolve_mailru(self, sess: requests.Session, url: str) -> dict[str, Any]:
        weblink = _parse_mailru_weblink(url)
        disp = sess.get("https://cloud.mail.ru/api/v2/dispatcher", timeout=20)
        disp.raise_for_status()
        disp_json = disp.json()
        get_list = ((disp_json.get("body") or {}).get("weblink_get") or [])
        if not get_list or not get_list[0].get("url"):
            raise ExtractionError("Mail.ru Cloud indirme sunucusu alınamadı.")
        cdn_base = str(get_list[0]["url"]).rstrip("/")

        files: list[dict[str, Any]] = []
        root_title = weblink.split("/")[-1]

        def _walk(sub_weblink: str, prefix: str) -> None:
            nonlocal root_title
            offset = 0
            limit = 500
            while True:
                resp = sess.get(
                    "https://cloud.mail.ru/api/v2/folder",
                    params={"weblink": sub_weblink, "offset": offset, "limit": limit},
                    timeout=20,
                )
                if resp.status_code == 404:
                    raise ExtractionError("Mail.ru Bulut bağlantısı bulunamadı, silinmiş veya süresi dolmuş.")
                if resp.status_code == 403:
                    raise PasswordRequiredError("Bu Mail.ru Bulut bağlantısı şifre veya erişim izni gerektiriyor.")
                resp.raise_for_status()
                payload = resp.json()
                status_code = payload.get("status", 200)
                if status_code == 404:
                    raise ExtractionError("Mail.ru Bulut bağlantısı bulunamadı, silinmiş veya süresi dolmuş.")
                if status_code == 403:
                    raise PasswordRequiredError("Bu Mail.ru Bulut bağlantısı erişim izni veya şifre gerektiriyor.")
                body = payload.get("body") or {}

                if offset == 0 and body.get("name") and not prefix:
                    root_title = str(body["name"])

                if body.get("type") == "file" or body.get("kind") == "file":
                    fname = str(body.get("name") or sub_weblink.split("/")[-1])
                    item_wl = str(body.get("weblink") or sub_weblink).lstrip("/")
                    encoded_wl = "/".join(quote(seg, safe="") for seg in item_wl.split("/"))
                    rel = f"{prefix}/{fname}" if prefix else fname
                    files.append({
                        "url": f"{cdn_base}/{encoded_wl}",
                        "name": fname,
                        "rel_path": rel,
                        "size": int(body.get("size") or 0),
                        "headers": {"Referer": "https://cloud.mail.ru/", "User-Agent": _UA},
                    })
                    break

                entries = body.get("list") or []
                if not entries:
                    break
                for entry in entries:
                    kind = entry.get("kind") or entry.get("type") or "file"
                    name = str(entry.get("name") or "file")
                    entry_wl = str(entry.get("weblink") or "").strip("/")
                    if not entry_wl:
                        continue
                    if kind == "folder":
                        sub_prefix = f"{prefix}/{name}" if prefix else name
                        _walk(entry_wl, sub_prefix)
                    else:
                        encoded_wl = "/".join(quote(seg, safe="") for seg in entry_wl.split("/"))
                        rel = f"{prefix}/{name}" if prefix else name
                        files.append({
                            "url": f"{cdn_base}/{encoded_wl}",
                            "name": name,
                            "rel_path": rel,
                            "size": int(entry.get("size") or 0),
                            "headers": {"Referer": "https://cloud.mail.ru/", "User-Agent": _UA},
                        })

                count_info = body.get("count") or {}
                total_entries = int(count_info.get("files", 0)) + int(count_info.get("folders", 0))
                offset += len(entries)
                if len(entries) < limit or (total_entries and offset >= total_entries):
                    break

        _walk(weblink, "")
        if not files:
            raise ExtractionError("Mail.ru Bulut bağlantısında indirilebilir dosya bulunamadı.")
        return {
            "title": root_title or "CloudMailRu",
            "host": "cloud.mail.ru",
            "files": files,
        }

    def _resolve_yandex(self, sess: requests.Session, url: str) -> dict[str, Any]:
        api_base = "https://cloud-api.yandex.net/v1/disk/public/resources"
        files: list[dict[str, Any]] = []
        root_title = "YandexDisk"

        def _walk(sub_path: str, prefix: str) -> None:
            nonlocal root_title
            offset = 0
            limit = 200
            while True:
                params: dict[str, Any] = {"public_key": url, "limit": limit, "offset": offset}
                if sub_path:
                    params["path"] = sub_path
                resp = sess.get(api_base, params=params, timeout=20)
                if resp.status_code == 404:
                    raise ExtractionError("Yandex Disk bağlantısı bulunamadı veya silinmiş.")
                resp.raise_for_status()
                data = resp.json()
                if offset == 0 and not prefix and data.get("name"):
                    root_title = str(data["name"])

                rtype = data.get("type")
                if rtype == "file":
                    dl_url = str(data.get("file") or "")
                    if not dl_url:
                        dl_resp = sess.get(f"{api_base}/download", params=params, timeout=20)
                        dl_resp.raise_for_status()
                        dl_url = str(dl_resp.json().get("href") or "")
                    name = str(data.get("name") or "yandex_file")
                    if dl_url:
                        files.append({
                            "url": dl_url,
                            "name": name,
                            "rel_path": f"{prefix}/{name}" if prefix else name,
                            "size": int(data.get("size") or 0),
                            "headers": {"User-Agent": _UA},
                        })
                    break

                embedded = data.get("_embedded") or {}
                items = embedded.get("items") or []
                for item in items:
                    itype = item.get("type")
                    name = str(item.get("name") or "file")
                    ipath = str(item.get("path") or "")
                    if itype == "dir":
                        _walk(ipath, f"{prefix}/{name}" if prefix else name)
                    else:
                        dl_url = str(item.get("file") or "")
                        if not dl_url and ipath:
                            dl_resp = sess.get(
                                f"{api_base}/download",
                                params={"public_key": url, "path": ipath},
                                timeout=20,
                            )
                            if dl_resp.ok:
                                dl_url = str(dl_resp.json().get("href") or "")
                        if dl_url:
                            files.append({
                                "url": dl_url,
                                "name": name,
                                "rel_path": f"{prefix}/{name}" if prefix else name,
                                "size": int(item.get("size") or 0),
                                "headers": {"User-Agent": _UA},
                            })

                total = int(embedded.get("total") or 0)
                offset += len(items)
                if not items or len(items) < limit or (total and offset >= total):
                    break

        _walk("", "")
        if not files:
            raise ExtractionError("Yandex Disk bağlantısında indirilebilir dosya bulunamadı.")
        return {
            "title": root_title,
            "host": "disk.yandex.ru",
            "files": files,
        }

    def _resolve_mediafire(self, sess: requests.Session, url: str) -> dict[str, Any]:
        folder_key = _parse_mediafire_folder_key(url)
        if folder_key:
            files: list[dict[str, Any]] = []
            root_title = folder_key

            def _walk_folder(fkey: str, prefix: str) -> None:
                nonlocal root_title
                for ctype in ("files", "folders"):
                    resp = sess.get(
                        "https://www.mediafire.com/api/1.5/folder/get_content.php",
                        params={
                            "content_type": ctype,
                            "filter": "all",
                            "order_by": "name",
                            "order_direction": "asc",
                            "chunk": 1,
                            "version": "1.5",
                            "folder_key": fkey,
                            "response_format": "json",
                        },
                        timeout=20,
                    )
                    resp.raise_for_status()
                    fc = (resp.json().get("response") or {}).get("folder_content") or {}
                    if ctype == "files":
                        for f in fc.get("files") or []:
                            links = f.get("links") or {}
                            page_link = str(links.get("normal_download") or "")
                            fname = str(f.get("filename") or "mediafire_file")
                            if not page_link:
                                continue
                            p_resp = sess.get(page_link, timeout=20)
                            p_resp.raise_for_status()
                            dl_url, _ = _decode_mediafire_html(p_resp.text, page_link)
                            files.append({
                                "url": dl_url,
                                "name": fname,
                                "rel_path": f"{prefix}/{fname}" if prefix else fname,
                                "size": int(f.get("size") or 0),
                                "headers": {"Referer": page_link, "User-Agent": _UA},
                            })
                    else:
                        for sub in fc.get("folders") or []:
                            sfkey = str(sub.get("folderkey") or "")
                            sfname = str(sub.get("name") or sfkey)
                            if sfkey:
                                _walk_folder(sfkey, f"{prefix}/{sfname}" if prefix else sfname)

            _walk_folder(folder_key, "")
            if not files:
                raise ExtractionError("MediaFire klasöründe indirilebilir dosya bulunamadı.")
            return {"title": root_title, "host": "mediafire.com", "files": files}

        resp = sess.get(url, timeout=20)
        if resp.status_code == 404:
            raise ExtractionError("MediaFire dosyası bulunamadı veya silinmiş.")
        resp.raise_for_status()
        if "Enter Password" in resp.text or 'name="downloadp"' in resp.text:
            raise PasswordRequiredError("Bu MediaFire dosyası şifre korumalıdır.")
        dl_url, fname = _decode_mediafire_html(resp.text, url)
        fname = fname or "mediafire_file"
        return {
            "title": fname,
            "host": "mediafire.com",
            "files": [{
                "url": dl_url,
                "name": fname,
                "rel_path": fname,
                "size": 0,
                "headers": {"Referer": url, "User-Agent": _UA},
            }],
        }

    def _resolve_dropbox(self, sess: requests.Session, url: str) -> dict[str, Any]:
        dl_url = _rewrite_dropbox_dl_url(url)
        fname = unquote(Path(urlparse(url).path).name) or "dropbox_file"
        size = 0
        try:
            head = sess.head(dl_url, allow_redirects=True, timeout=15)
            cd_name = _filename_from_cd(head.headers.get("Content-Disposition", ""))
            if cd_name:
                fname = cd_name
            size = int(head.headers.get("Content-Length") or 0)
        except Exception:
            pass
        return {
            "title": fname,
            "host": "dropbox.com",
            "files": [{
                "url": dl_url,
                "name": fname,
                "rel_path": fname,
                "size": size,
                "headers": {"User-Agent": _UA},
            }],
        }

    def _resolve_gdrive(self, sess: requests.Session, url: str) -> dict[str, Any]:
        if "/drive/folders/" in url.lower():
            raise ExtractionError(
                "Google Drive herkese açık klasör bağlantıları doğrudan tek linkle indirilemiyor. "
                "Dosya bağlantısı kullanın veya Drive üzerinden ZIP olarak indirin."
            )
        fid = _parse_gdrive_file_id(url)
        if not fid:
            raise ExtractionError("Geçersiz Google Drive bağlantısı (dosya ID'si bulunamadı).")
        dl_url = f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
        fname = f"gdrive_{fid}"
        size = 0
        try:
            r = sess.get(dl_url, stream=True, allow_redirects=True, timeout=20)
            try:
                cd_name = _filename_from_cd(r.headers.get("Content-Disposition", ""))
                if cd_name:
                    fname = cd_name
                ctype = (r.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    html = r.text
                    soup = BeautifulSoup(html, "html.parser")
                    form = soup.select_one("form#download-form")
                    if form and form.get("action"):
                        action = str(form.get("action"))
                        params = {
                            inp.get("name"): inp.get("value", "")
                            for inp in form.select("input[name]")
                        }
                        dl_url = f"{action}?{urlencode(params)}"
                    elif "ServiceLogin" in html or "Sign in" in html:
                        raise ExtractionError("Bu Google Drive dosyası özel veya giriş gerektiriyor.")
                else:
                    size = int(r.headers.get("Content-Length") or 0)
            finally:
                r.close()
        except ExtractionError:
            raise
        except Exception:
            pass
        return {
            "title": fname,
            "host": "drive.google.com",
            "files": [{
                "url": dl_url,
                "name": fname,
                "rel_path": fname,
                "size": size,
                "headers": {"User-Agent": _UA},
            }],
        }

    def _resolve_buzzheavier(self, sess: requests.Session, url: str) -> dict[str, Any]:
        clean = url.split("?")[0].rstrip("/")
        dl_probe = clean if clean.endswith("/download") else f"{clean}/download"
        resp = sess.get(
            dl_probe,
            headers={"hx-request": "true", "hx-current-url": clean, "Referer": clean},
            allow_redirects=False,
            timeout=20,
        )
        redirect_url = resp.headers.get("hx-redirect") or resp.headers.get("location") or ""
        if not redirect_url:
            raise ExtractionError("BuzzHeavier indirme bağlantısı çözülemedi veya dosya silinmiş.")
        if not redirect_url.startswith(("http://", "https://")):
            redirect_url = urljoin(clean, redirect_url)
        fname = unquote(Path(urlparse(redirect_url).path).name) or clean.split("/")[-1]
        return {
            "title": fname,
            "host": _hostname(url),
            "files": [{
                "url": redirect_url,
                "name": fname,
                "rel_path": fname,
                "size": 0,
                "headers": {"Referer": clean, "User-Agent": _UA},
            }],
        }

    def _resolve_krakenfiles(self, sess: requests.Session, url: str) -> dict[str, Any]:
        m = re.search(r"/view/([A-Za-z0-9]+)", url)
        if not m:
            raise ExtractionError("Geçersiz KrakenFiles bağlantısı.")
        file_id = m.group(1)
        page = sess.get(url, timeout=20)
        if page.status_code == 404:
            raise ExtractionError("KrakenFiles dosyası bulunamadı veya silinmiş.")
        page.raise_for_status()
        token = _extract_kraken_token(page.text)
        if not token:
            raise ExtractionError("KrakenFiles güvenlik belirteci alınamadı.")
        post = sess.post(
            f"https://krakenfiles.com/download/{file_id}",
            data={"token": token},
            headers={"Referer": url, "hash": file_id, "X-Requested-With": "XMLHttpRequest"},
            timeout=20,
        )
        post.raise_for_status()
        dl_url = str(post.json().get("url") or "")
        if not dl_url:
            raise ExtractionError("KrakenFiles indirme bağlantısı alınamadı.")
        if dl_url.startswith("//"):
            dl_url = "https:" + dl_url
        fname = unquote(Path(urlparse(dl_url).path).name) or f"kraken_{file_id}"
        return {
            "title": fname,
            "host": "krakenfiles.com",
            "files": [{
                "url": dl_url,
                "name": fname,
                "rel_path": fname,
                "size": 0,
                "headers": {"Referer": url, "User-Agent": _UA},
            }],
        }

    def _resolve_workupload(self, sess: requests.Session, url: str) -> dict[str, Any]:
        fid = _extract_workupload_id(url)
        if not fid:
            raise ExtractionError("Geçersiz Workupload bağlantısı.")
        page = sess.get(f"https://workupload.com/file/{fid}", timeout=20)
        if page.status_code == 404:
            raise ExtractionError("Workupload dosyası bulunamadı veya silinmiş.")
        page.raise_for_status()
        api_resp = sess.get(
            f"https://workupload.com/api/file/getDownloadServer/{fid}",
            headers={"Referer": f"https://workupload.com/file/{fid}", "X-Requested-With": "XMLHttpRequest"},
            timeout=20,
        )
        api_resp.raise_for_status()
        data = api_resp.json().get("data") or {}
        dl_url = str(data.get("url") or "")
        if not dl_url:
            raise ExtractionError("Workupload indirme sunucusu alınamadı.")
        soup = BeautifulSoup(page.text, "html.parser")
        title_el = soup.select_one("h1") or soup.select_one(".title")
        fname = (title_el.get_text(strip=True) if title_el else "") or unquote(Path(urlparse(dl_url).path).name) or f"workupload_{fid}"
        return {
            "title": fname,
            "host": "workupload.com",
            "files": [{
                "url": dl_url,
                "name": fname,
                "rel_path": fname,
                "size": 0,
                "headers": {"Referer": url, "User-Agent": _UA},
            }],
        }

    def _resolve_catbox(self, url: str) -> dict[str, Any]:
        fname = unquote(Path(urlparse(url).path).name) or "catbox_file"
        return {
            "title": fname,
            "host": _hostname(url),
            "files": [{
                "url": url,
                "name": fname,
                "rel_path": fname,
                "size": 0,
                "headers": {"User-Agent": _UA},
            }],
        }

    # ------------------------------------------------------------------
    # BaseExtractor interface
    # ------------------------------------------------------------------

    def extract_info(self, url: str) -> dict[str, Any]:
        resolved = self._resolve_cached(url)
        files = resolved.get("files") or []
        is_playlist = len(files) > 1
        items = [
            {
                "title": f["name"],
                "url": f["url"],
                "filesize": int(f.get("size") or 0),
                "duration": None,
                "thumbnail": None,
            }
            for f in files
        ]
        ext = Path(files[0]["name"]).suffix.lstrip(".") if files else "bin"
        return {
            "title": resolved.get("title") or "Cloud Download",
            "thumbnail": _favicon(resolved.get("host") or _hostname(url)),
            "duration": None,
            "formats": [{
                "format_id": "original",
                "ext": ext or "bin",
                "quality": "original",
                "filesize": sum(int(f.get("size") or 0) for f in files),
            }],
            "is_playlist": is_playlist,
            "item_count": len(files),
            "playlist_items": items,
        }

    def download(
        self,
        url: str,
        output_path: str,
        format_id: str = "best",
        progress_hook: Optional[Callable[[dict[str, Any]], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        **kwargs: Any,
    ) -> str:
        from src.extractors.fast_downloader import download_file_fast

        pause_event = kwargs.get("pause_event")
        resolved = self._resolve_cached(url)
        files = resolved.get("files") or []
        if not files:
            raise ExtractionError("İndirilebilir dosya bulunamadı.")

        dest = Path(output_path)
        dest.mkdir(parents=True, exist_ok=True)

        total_cnt = len(files)
        last_path = ""
        for idx, entry in enumerate(files, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise ExtractionCancelled("İndirme iptal edildi.")

            rel = _safe_rel_path(entry.get("rel_path") or entry.get("name") or f"file_{idx}")
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)

            disp_name = entry.get("name") or rel.name
            if progress_hook:
                progress_hook({
                    "status": "downloading",
                    "status_detail": "",
                    "filename": disp_name,
                    "item_index": idx,
                    "item_count": total_cnt,
                    "item_title": resolved.get("title") or disp_name,
                    "downloaded_bytes": 0,
                    "total_bytes": int(entry.get("size") or 0),
                })

            download_file_fast(
                url=entry["url"],
                target_path=target,
                headers=dict(entry.get("headers") or {}),
                progress_hook=progress_hook,
                cancel_event=cancel_event,
                pause_event=pause_event,
                display_name=disp_name,
                item_idx=idx,
                item_cnt=total_cnt,
                known_size=int(entry.get("size") or 0),
            )
            last_path = str(target)

        if not last_path:
            raise ExtractionError("Hiçbir dosya indirilemedi.")

        if progress_hook:
            progress_hook({
                "status": "finished",
                "status_detail": "",
                "filename": last_path,
                "item_index": total_cnt,
                "item_count": total_cnt,
                "speed": 0.0,
            })

        return last_path if total_cnt == 1 else str(dest)
