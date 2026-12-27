"""
Suylios Downloader - Content-Based Media Deduplication (Opt-In).

Detects duplicate images and videos by actual content rather than filename:
  - Tier 1: Exact byte match (size bucket -> 64 KB head/mid/tail blake2b -> full blake2b)
  - Tier 2: Perceptual image dHash (64-bit 9x8 grayscale via Pillow)
  - Tier 3: Perceptual video 3-frame dHash (15% / 50% / 85% via ffmpeg) + duration match

When duplicates are found, compares ``(pixel_area, file_size)`` and removes the
lower-quality copy safely.
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from src.config import config

logger = logging.getLogger("suylios.dedup")

_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tiff", ".avif"})
_VIDEO_EXTS = frozenset({".mp4", ".m4v", ".webm", ".mov", ".mkv", ".avi", ".flv", ".ts", ".wmv"})
_SKIP_EXTS = frozenset({".part", ".tmp", ".ytdl", ".download", ".downloading", ".meta", ".json", ".txt"})
_PARTIAL_CHUNK = 64 * 1024
_FULL_CHUNK = 1024 * 1024

_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_RES_RE = re.compile(r"Video:.*?(\d{2,5})x(\d{2,5})")


@dataclass
class _MediaRecord:
    path: Path
    size: int
    pixel_area: int = 0
    width: int = 0
    height: int = 0
    partial_hash: str = ""
    full_hash: str = ""
    image_dhash: Optional[int] = None
    duration: float = 0.0
    video_dhashes: Optional[tuple[int, int, int]] = None
    video_probe_done: bool = False


@dataclass
class DedupResult:
    is_duplicate: bool
    kept_path: Path
    removed_path: Optional[Path] = None
    reason: str = ""


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _dhash_from_gray9x8(pixels: bytes) -> Optional[int]:
    if len(pixels) < 72:
        return None
    val = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            val = (val << 1) | (1 if pixels[base + col] > pixels[base + col + 1] else 0)
    return val


def _partial_blake2b(path: Path, size: int) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as fh:
        h.update(fh.read(_PARTIAL_CHUNK))
        if size > _PARTIAL_CHUNK * 2:
            mid = max(0, (size // 2) - (_PARTIAL_CHUNK // 2))
            fh.seek(mid)
            h.update(fh.read(_PARTIAL_CHUNK))
        if size > _PARTIAL_CHUNK:
            fh.seek(max(0, size - _PARTIAL_CHUNK))
            h.update(fh.read(_PARTIAL_CHUNK))
    return h.hexdigest()


def _full_blake2b(path: Path) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_FULL_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _compute_image_meta(path: Path) -> tuple[Optional[int], int, int]:
    try:
        from PIL import Image

        with Image.open(path) as img:
            w, h = img.size
            resample = getattr(Image, "Resampling", Image).BILINEAR
            gray = img.convert("L").resize((9, 8), resample)
            return _dhash_from_gray9x8(gray.tobytes()), int(w), int(h)
    except Exception:
        return None, 0, 0


def _probe_video(ffmpeg_bin: Optional[str], path: Path) -> tuple[float, int, int]:
    if not ffmpeg_bin:
        return 0.0, 0, 0
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if __import__("os").name == "nt" else 0
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-i", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=cflags,
        )
        stderr = res.stderr or ""
        dur = 0.0
        m_dur = _DUR_RE.search(stderr)
        if m_dur:
            dur = int(m_dur.group(1)) * 3600.0 + int(m_dur.group(2)) * 60.0 + float(m_dur.group(3))
        w = h = 0
        m_res = _RES_RE.search(stderr)
        if m_res:
            w, h = int(m_res.group(1)), int(m_res.group(2))
        return dur, w, h
    except Exception:
        return 0.0, 0, 0


def _extract_video_frame_dhash(ffmpeg_bin: str, path: Path, ts_sec: float) -> Optional[int]:
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if __import__("os").name == "nt" else 0
    try:
        res = subprocess.run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel", "error",
                "-ss", f"{max(0.0, ts_sec):.3f}",
                "-i", str(path),
                "-frames:v", "1",
                "-vf", "scale=9:8,format=gray",
                "-f", "rawvideo",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            creationflags=cflags,
        )
        if res.returncode == 0 and len(res.stdout) >= 72:
            return _dhash_from_gray9x8(res.stdout[:72])
    except Exception:
        pass
    return None


def _compute_video_dhashes(ffmpeg_bin: Optional[str], path: Path, duration: float) -> Optional[tuple[int, int, int]]:
    if not ffmpeg_bin or duration <= 0.0:
        return None
    hashes: list[int] = []
    for frac in (0.15, 0.50, 0.85):
        ts = max(0.0, min(max(0.0, duration - 0.1), duration * frac))
        dh = _extract_video_frame_dhash(ffmpeg_bin, path, ts)
        if dh is None:
            return None
        hashes.append(dh)
    return (hashes[0], hashes[1], hashes[2])


def _is_candidate_file(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low.endswith((".suylios-part", ".suylios-part.meta", ".suylios-tmp", ".downloading")):
        return False
    if ".suylios-tmp." in name_low:
        return False
    if path.suffix.lower() in _SKIP_EXTS:
        return False
    return path.is_file()


def _aspect_similar(w1: int, h1: int, w2: int, h2: int, tol: float = 0.08) -> bool:
    if not (w1 > 0 and h1 > 0 and w2 > 0 and h2 > 0):
        return True
    r1 = w1 / h1
    r2 = w2 / h2
    return abs(r1 - r2) / max(r1, r2) <= tol


def _duration_similar(d1: float, d2: float) -> bool:
    if d1 <= 0.0 or d2 <= 0.0:
        return False
    return abs(d1 - d2) <= max(2.5, 0.05 * max(d1, d2))


class MediaDeduplicator:
    """Thread-safe 3-tier content-based duplicate detector for one destination folder."""

    def __init__(self, target_dir: Path, ffmpeg_path: Optional[str] = None) -> None:
        self.target_dir = Path(target_dir)
        self._ffmpeg = ffmpeg_path if ffmpeg_path is not None else config.get_ffmpeg_path()
        self._lock = threading.Lock()
        self._indexed = False
        self._by_size: dict[int, list[_MediaRecord]] = {}
        self._images: list[_MediaRecord] = []
        self._videos: list[_MediaRecord] = []
        self._paths_seen: set[str] = set()
        self.checked = 0
        self.duplicates_removed = 0

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "checked": self.checked,
                "duplicates_removed": self.duplicates_removed,
            }

    def _build_record(self, path: Path) -> Optional[_MediaRecord]:
        try:
            st = path.stat()
        except OSError:
            return None
        if st.st_size <= 0:
            return None
        rec = _MediaRecord(path=path, size=int(st.st_size))
        ext = path.suffix.lower()
        if ext in _IMAGE_EXTS:
            dh, w, h = _compute_image_meta(path)
            rec.image_dhash = dh
            rec.width = w
            rec.height = h
            rec.pixel_area = w * h
        elif ext in _VIDEO_EXTS:
            dur, w, h = _probe_video(self._ffmpeg, path)
            rec.duration = dur
            rec.width = w
            rec.height = h
            rec.pixel_area = w * h
            rec.video_probe_done = True
        return rec

    def _ensure_partial(self, rec: _MediaRecord) -> str:
        if not rec.partial_hash:
            try:
                rec.partial_hash = _partial_blake2b(rec.path, rec.size)
            except OSError:
                return ""
        return rec.partial_hash

    def _ensure_full(self, rec: _MediaRecord) -> str:
        if not rec.full_hash:
            try:
                rec.full_hash = _full_blake2b(rec.path)
            except OSError:
                return ""
        return rec.full_hash

    def _ensure_video_dhashes(self, rec: _MediaRecord) -> Optional[tuple[int, int, int]]:
        if rec.video_dhashes is None and rec.duration > 0.0:
            rec.video_dhashes = _compute_video_dhashes(self._ffmpeg, rec.path, rec.duration)
        return rec.video_dhashes

    def _register_record(self, rec: _MediaRecord) -> None:
        key = str(rec.path.resolve())
        self._paths_seen.add(key)
        self._by_size.setdefault(rec.size, []).append(rec)
        ext = rec.path.suffix.lower()
        if ext in _IMAGE_EXTS and rec.image_dhash is not None:
            self._images.append(rec)
        elif ext in _VIDEO_EXTS and rec.duration > 0.0:
            self._videos.append(rec)

    def _unregister_record(self, rec: _MediaRecord) -> None:
        key = str(rec.path.resolve())
        self._paths_seen.discard(key)
        bucket = self._by_size.get(rec.size)
        if bucket and rec in bucket:
            bucket.remove(rec)
        if rec in self._images:
            self._images.remove(rec)
        if rec in self._videos:
            self._videos.remove(rec)

    def _find_match(self, rec: _MediaRecord) -> tuple[Optional[_MediaRecord], str]:
        # Tier 1: exact byte content
        peers = self._by_size.get(rec.size) or []
        if peers:
            p_hash = self._ensure_partial(rec)
            if p_hash:
                for peer in peers:
                    if not peer.path.exists():
                        continue
                    if self._ensure_partial(peer) != p_hash:
                        continue
                    f_hash = self._ensure_full(rec)
                    if f_hash and self._ensure_full(peer) == f_hash:
                        return peer, "exact_hash"

        ext = rec.path.suffix.lower()
        # Tier 2: perceptual image dHash
        if ext in _IMAGE_EXTS and rec.image_dhash is not None:
            for peer in self._images:
                if not peer.path.exists() or peer.image_dhash is None:
                    continue
                if not _aspect_similar(rec.width, rec.height, peer.width, peer.height):
                    continue
                if _hamming(rec.image_dhash, peer.image_dhash) <= 4:
                    return peer, "image_dhash"

        # Tier 3: perceptual video 3-frame dHash + duration match
        if ext in _VIDEO_EXTS and rec.duration > 0.0 and self._ffmpeg:
            candidates = [
                peer for peer in self._videos
                if peer.path.exists() and _duration_similar(rec.duration, peer.duration)
            ]
            if candidates:
                new_dh = self._ensure_video_dhashes(rec)
                if new_dh is not None:
                    for peer in candidates:
                        peer_dh = self._ensure_video_dhashes(peer)
                        if peer_dh is None:
                            continue
                        dists = [_hamming(new_dh[i], peer_dh[i]) for i in range(3)]
                        avg_d = sum(dists) / 3.0
                        if avg_d <= 6.0 and max(dists) <= 10:
                            return peer, "video_dhash"

        return None, ""

    def _safe_unlink(self, path: Path) -> bool:
        try:
            path.unlink()
            return True
        except OSError as exc:
            logger.debug("Dedup could not remove %s: %s", path, exc)
            return False

    def _index_existing_locked(self, exclude_resolved: Optional[str] = None) -> None:
        if self._indexed:
            return
        self._indexed = True
        if not self.target_dir.is_dir():
            return
        for entry in sorted(self.target_dir.iterdir()):
            if not _is_candidate_file(entry):
                continue
            resolved = str(entry.resolve())
            if exclude_resolved and resolved == exclude_resolved:
                continue
            if resolved in self._paths_seen:
                continue
            rec = self._build_record(entry)
            if rec is not None:
                self._register_record(rec)

    def check_and_register(self, file_path: Path) -> DedupResult:
        """Check *file_path* against indexed files in ``target_dir`` and remove lower-quality duplicate."""
        path = Path(file_path)
        if not _is_candidate_file(path):
            return DedupResult(is_duplicate=False, kept_path=path)

        resolved = str(path.resolve())
        with self._lock:
            self._index_existing_locked(exclude_resolved=resolved)
            if resolved in self._paths_seen:
                return DedupResult(is_duplicate=False, kept_path=path)

            rec = self._build_record(path)
            if rec is None:
                return DedupResult(is_duplicate=False, kept_path=path)

            self.checked += 1
            match, reason = self._find_match(rec)
            if match is None:
                self._register_record(rec)
                return DedupResult(is_duplicate=False, kept_path=path)

            new_score = (rec.pixel_area, rec.size)
            old_score = (match.pixel_area, match.size)
            if new_score > old_score:
                if self._safe_unlink(match.path):
                    self.duplicates_removed += 1
                    logger.info("Dedup replaced lower-quality %s with %s (%s)", match.path.name, path.name, reason)
                    self._unregister_record(match)
                    self._register_record(rec)
                    return DedupResult(
                        is_duplicate=True,
                        kept_path=path,
                        removed_path=match.path,
                        reason=reason,
                    )
                self._register_record(rec)
                return DedupResult(is_duplicate=False, kept_path=path)

            if self._safe_unlink(path):
                self.duplicates_removed += 1
                logger.info("Dedup removed duplicate %s (matched %s, %s)", path.name, match.path.name, reason)
                return DedupResult(
                    is_duplicate=True,
                    kept_path=match.path,
                    removed_path=path,
                    reason=reason,
                )
            self._register_record(rec)
            return DedupResult(is_duplicate=False, kept_path=path)

    def deduplicate_directory(self, paths: Optional[Iterable[Path]] = None) -> dict[str, int]:
        """Deduplicate *paths* (or all candidate files in ``target_dir``)."""
        if paths is None:
            candidates = sorted(p for p in self.target_dir.iterdir() if _is_candidate_file(p)) if self.target_dir.is_dir() else []
        else:
            candidates = [Path(p) for p in paths if _is_candidate_file(Path(p))]

        for cand in candidates:
            self.check_and_register(cand)
        return self.stats
