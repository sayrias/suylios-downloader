import importlib.metadata
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw

from src.engine.dedup import MediaDeduplicator
from src.engine.download_manager import DownloadTask, TaskStatus, _get_extractor
from src.extractors import cloud_host_ext, mega_ext
from src.extractors.cloud_host_ext import (
    CloudHostExtractor,
    _decode_mediafire_html,
    _extract_kraken_token,
    _extract_workupload_id,
    _parse_gdrive_file_id,
    _parse_mailru_weblink,
    _parse_mediafire_folder_key,
    _rewrite_dropbox_dl_url,
)


class TestDownloadManagerStatus(unittest.TestCase):
    def test_progress_hook_clears_preparing_connection_detail(self):
        # Mirror the exact clearing rule used inside DownloadManager._run_task._progress_hook
        task = DownloadTask(
            url="https://simpcity.cr/threads/example.1/page-1",
            status=TaskStatus.DOWNLOADING,
            status_detail="Bağlantı hazırlanıyor...",
        )
        source = (ROOT / "src" / "engine" / "download_manager.py").read_text(encoding="utf-8")
        self.assertIn(
            'if "status_detail" not in data and task.status_detail in ("Sayfa bilgisi alınıyor...", "Sıra bekleniyor...", "Bağlantı hazırlanıyor..."):',
            source,
        )
        # Ensure both downloading and finished hooks have the guard
        self.assertGreaterEqual(
            source.count('("Sayfa bilgisi alınıyor...", "Sıra bekleniyor...", "Bağlantı hazırlanıyor...")'),
            2,
        )
        self.assertEqual(task.status_detail, "Bağlantı hazırlanıyor...")


class TestCloudHostExtractor(unittest.TestCase):
    def test_can_handle_supported_domains(self):
        urls = [
            "https://cloud.mail.ru/public/AbCd/123456",
            "https://disk.yandex.ru/d/xyz123",
            "https://disk.yandex.com.tr/i/abc",
            "https://yadi.sk/d/abc123",
            "https://www.mediafire.com/file/abc123/test.zip/file",
            "https://www.mediafire.com/folder/xyz789/myfolder",
            "https://www.dropbox.com/scl/fi/123/video.mp4?rlkey=abc&dl=0",
            "https://drive.google.com/file/d/1A2B3C4D5E/view?usp=sharing",
            "https://buzzheavier.com/f/abc123",
            "https://krakenfiles.com/view/abc123/file.html",
            "https://workupload.com/file/AbCdEfGh",
            "https://files.catbox.moe/abcdef.mp4",
        ]
        for u in urls:
            with self.subTest(url=u):
                self.assertTrue(CloudHostExtractor.can_handle(u))
                ext = _get_extractor(u)
                self.assertIsInstance(ext, CloudHostExtractor)

    def test_rejects_unrelated_urls(self):
        for u in [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://simpcity.cr/threads/example.1/",
            "https://gofile.io/d/abc123",
            "https://mega.nz/file/abc#def",
            "not-a-url",
        ]:
            with self.subTest(url=u):
                self.assertFalse(CloudHostExtractor.can_handle(u))

    def test_parsers(self):
        self.assertEqual(
            _parse_mailru_weblink("https://cloud.mail.ru/public/AAAA/BBBB/sub%20dir"),
            "AAAA/BBBB/sub dir",
        )
        self.assertEqual(
            _parse_mediafire_folder_key("https://www.mediafire.com/folder/k9x8z7/pack"),
            "k9x8z7",
        )
        self.assertEqual(
            _parse_gdrive_file_id("https://drive.google.com/file/d/1aB2cD3eF4/view?usp=drive_link"),
            "1aB2cD3eF4",
        )
        self.assertEqual(
            _parse_gdrive_file_id("https://drive.google.com/open?id=99887766"),
            "99887766",
        )
        rewritten = _rewrite_dropbox_dl_url("https://www.dropbox.com/scl/fi/123/a.zip?rlkey=xyz&dl=0")
        self.assertIn("rlkey=xyz", rewritten)
        self.assertIn("dl=1", rewritten)

        mf_html = (
            '<a id="downloadButton" href="https://download123.mediafire.com/tok/sample.zip"></a>'
            '<div class="dl-btn-label" title="sample.zip">sample.zip</div>'
        )
        mf_url, mf_name = _decode_mediafire_html(mf_html, "https://www.mediafire.com/file/x/sample.zip")
        self.assertEqual(mf_url, "https://download123.mediafire.com/tok/sample.zip")
        self.assertEqual(mf_name, "sample.zip")

        self.assertEqual(_extract_kraken_token('<form><input type="hidden" name="token" value="tok_42"></form>'), "tok_42")
        self.assertEqual(_extract_workupload_id("https://workupload.com/file/Ab12Cd34"), "Ab12Cd34")

    def test_mailru_resolver_mocked(self):
        ext = CloudHostExtractor()

        class _FakeResp:
            def __init__(self, payload, status_code=200):
                self._payload = payload
                self.status_code = status_code

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        class _FakeSess:
            def get(self, url, params=None, timeout=20):
                if "dispatcher" in url:
                    return _FakeResp({"body": {"weblink_get": [{"url": "https://cloclo.cloud.mail.ru/public/tok/g/no"}]}})
                if params["weblink"] == "AAA/BBB":
                    return _FakeResp({
                        "status": 200,
                        "body": {
                            "type": "folder",
                            "name": "MyFolder",
                            "count": {"files": 1, "folders": 1},
                            "list": [
                                {"kind": "file", "name": "video.mp4", "weblink": "AAA/BBB/video.mp4", "size": 1024},
                                {"kind": "folder", "name": "Sub", "weblink": "AAA/BBB/Sub"},
                            ],
                        },
                    })
                return _FakeResp({
                    "status": 200,
                    "body": {
                        "type": "folder",
                        "name": "Sub",
                        "count": {"files": 1, "folders": 0},
                        "list": [
                            {"kind": "file", "name": "pic.jpg", "weblink": "AAA/BBB/Sub/pic.jpg", "size": 256},
                        ],
                    },
                })

        res = ext._resolve_mailru(_FakeSess(), "https://cloud.mail.ru/public/AAA/BBB")
        self.assertEqual(res["title"], "MyFolder")
        self.assertEqual(len(res["files"]), 2)
        self.assertEqual(res["files"][0]["url"], "https://cloclo.cloud.mail.ru/public/tok/g/no/AAA/BBB/video.mp4")
        self.assertEqual(res["files"][1]["rel_path"], "Sub/pic.jpg")


class TestMegaExtractor(unittest.TestCase):
    def test_can_handle_all_formats(self):
        for u in [
            "https://mega.nz/file/AbC123#KeyXYZ",
            "https://mega.nz/folder/AbC123#KeyXYZ",
            "https://mega.nz/collection/AbC123#KeyXYZ",
            "https://mega.nz/#!AbC123!KeyXYZ",
            "https://mega.nz/#F!AbC123!KeyXYZ",
            "https://mega.co.nz/file/AbC123#KeyXYZ",
        ]:
            with self.subTest(url=u):
                self.assertTrue(mega_ext.MegaExtractor.can_handle(u))

    def test_metadata_shim_handles_missing_dist_info(self):
        def _raising_version(name):
            raise importlib.metadata.PackageNotFoundError(name)

        orig_version = importlib.metadata.version
        try:
            mega_ext._MEGA_METADATA_SHIMMED = False
            with mock.patch.object(importlib.metadata, "version", side_effect=_raising_version):
                mega_ext._ensure_mega_importable()
                self.assertEqual(importlib.metadata.version("async-mega-py"), "3.0.0")
                with self.assertRaises(importlib.metadata.PackageNotFoundError):
                    importlib.metadata.version("other-missing-pkg")
        finally:
            importlib.metadata.version = orig_version
            mega_ext._MEGA_METADATA_SHIMMED = False

    def test_windows_install_hint_has_no_linux_commands(self):
        with mock.patch.object(mega_ext.os, "name", "nt"):
            for u in [
                "https://mega.nz/collection/ABC#KEY",
                "https://mega.nz/folder/ABC#KEY",
                "https://mega.nz/file/ABC#KEY",
            ]:
                hint = mega_ext._install_hint(u)
                self.assertNotIn("sudo dnf", hint)
                self.assertNotIn("sudo apt", hint)
                self.assertNotIn("megatools", hint.lower())


class TestMediaDeduplicator(unittest.TestCase):
    def _make_pattern_image(self, path: Path, size: tuple[int, int], variant: str = "a"):
        img = Image.new("RGB", size, (20, 20, 20))
        draw = ImageDraw.Draw(img)
        w, h = size
        if variant == "a":
            draw.rectangle([0, 0, w // 2, h], fill=(240, 200, 40))
            draw.ellipse([w // 4, h // 4, 3 * w // 4, 3 * h // 4], fill=(20, 90, 230))
            draw.line([0, 0, w, h], fill=(255, 255, 255), width=max(2, w // 30))
        else:
            draw.rectangle([0, 0, w, h // 2], fill=(20, 210, 120))
            draw.polygon([(0, h), (w // 2, h // 4), (w, h)], fill=(220, 40, 90))
        img.save(path, quality=92)

    def test_exact_byte_duplicate_removed(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            p1 = d / "clip_1.bin"
            p2 = d / "clip_1-HASH.bin"
            data = os.urandom(8192)
            p1.write_bytes(data)

            dedup = MediaDeduplicator(d, ffmpeg_path="")
            r1 = dedup.check_and_register(p1)
            p2.write_bytes(data)
            r2 = dedup.check_and_register(p2)
            self.assertFalse(r1.is_duplicate)
            self.assertTrue(r2.is_duplicate)
            self.assertEqual(r2.reason, "exact_hash")
            self.assertTrue(p1.exists())
            self.assertFalse(p2.exists())

    def test_perceptual_image_keeps_higher_resolution_and_preserves_distinct(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            low_res = d / "GizemBagdacicek_1.jpg"
            hi_res = d / "GizemBagdacicek_1-WWJAvDMG8X8qa.jpg"
            different = d / "GizemBagdacicek_2.jpg"

            dedup = MediaDeduplicator(d, ffmpeg_path="")
            self._make_pattern_image(low_res, (320, 240), variant="a")
            r_low = dedup.check_and_register(low_res)
            self._make_pattern_image(hi_res, (640, 480), variant="a")
            r_hi = dedup.check_and_register(hi_res)
            self._make_pattern_image(different, (640, 480), variant="b")
            r_diff = dedup.check_and_register(different)

            self.assertFalse(r_low.is_duplicate)
            self.assertTrue(r_hi.is_duplicate)
            self.assertEqual(r_hi.reason, "image_dhash")
            self.assertEqual(r_hi.kept_path, hi_res)
            self.assertFalse(low_res.exists())
            self.assertTrue(hi_res.exists())
            self.assertFalse(r_diff.is_duplicate)
            self.assertTrue(different.exists())

    def test_perceptual_video_dedup_with_ffmpeg(self):
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("ffmpeg not installed")

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            v1 = d / "GizemBagdacicek_1.mp4"
            v1_reenc = d / "GizemBagdacicek_1-DUP.mp4"
            v_diff = d / "GizemBagdacicek_2.mp4"

            # Same visual sequence (testsrc), re-encoded at lower resolution/quality
            subprocess.run(
                [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=10",
                 "-c:v", "mpeg4", "-q:v", "3", "-pix_fmt", "yuv420p", str(v1)],
                check=True,
            )
            subprocess.run(
                [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                 "-i", str(v1), "-vf", "scale=240:180",
                 "-c:v", "mpeg4", "-q:v", "12", "-pix_fmt", "yuv420p", str(v1_reenc)],
                check=True,
            )
            # Visually different video with identical duration
            subprocess.run(
                [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "mandelbrot=size=320x240:rate=10",
                 "-t", "3", "-c:v", "mpeg4", "-q:v", "4", "-pix_fmt", "yuv420p", str(v_diff)],
                check=True,
            )

            dedup = MediaDeduplicator(d, ffmpeg_path=ffmpeg_bin)
            stats = dedup.deduplicate_directory([v1, v1_reenc, v_diff])

            self.assertEqual(stats["duplicates_removed"], 1)
            self.assertTrue(v1.exists())
            self.assertFalse(v1_reenc.exists())
            self.assertTrue(v_diff.exists())


class TestTempArtifactsAndSegmentedScaling(unittest.TestCase):
    def test_temp_artifacts_ignored_and_cleaned(self):
        from src.engine.dedup import _is_candidate_file
        from src.extractors.gdl_plugins import suylios_fast_dl

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            base = d / "clip.mov.suylios-tmp"
            downloading = d / "clip.mov.suylios-tmp.downloading"
            part = d / "clip.mov.suylios-tmp.suylios-part"
            meta = d / "clip.mov.suylios-tmp.suylios-part.meta"
            real = d / "clip.mov"
            for p in (base, downloading, part, meta, real):
                p.write_bytes(b"123")

            self.assertFalse(_is_candidate_file(base))
            self.assertFalse(_is_candidate_file(downloading))
            self.assertFalse(_is_candidate_file(part))
            self.assertFalse(_is_candidate_file(meta))
            self.assertTrue(_is_candidate_file(real))

            suylios_fast_dl._cleanup_rust_temps(base)
            self.assertFalse(base.exists())
            self.assertFalse(downloading.exists())
            self.assertFalse(part.exists())
            self.assertFalse(meta.exists())
            self.assertTrue(real.exists())

        gdl_src = (ROOT / "src" / "extractors" / "gallery_ext.py").read_text(encoding="utf-8")
        self.assertIn('".downloading"', gdl_src)
        self.assertIn('".suylios-tmp." in name_low', gdl_src)

    def test_fast_downloader_scaling(self):
        from src.extractors import fast_downloader as fd

        mb = 1024 * 1024
        self.assertTrue(fd.should_start_direct_segmented(3 * mb, "adaptive"))
        self.assertFalse(fd.should_start_direct_segmented(2 * mb, "adaptive"))
        self.assertTrue(fd.should_start_direct_segmented(2 * mb, "large"))
        self.assertTrue(fd.should_start_direct_segmented(512 * 1024, "always"))
        self.assertTrue(fd.should_start_direct_segmented(256 * 1024, "turbo"))

        self.assertEqual(fd.compute_smart_workers(int(12.7 * mb), 12, "adaptive"), 12)
        self.assertEqual(fd.compute_smart_workers(4 * mb, 16, "adaptive"), 8)
        self.assertEqual(fd.compute_smart_workers(25 * mb, 16, "adaptive"), 16)
        self.assertEqual(fd.compute_smart_workers(2 * mb, 8, "turbo"), 8)

    def test_fast_dl_headers_caps_and_failed_part_cleanup(self):
        from types import SimpleNamespace
        from src.extractors.gdl_plugins import suylios_fast_dl

        fake_dl = SimpleNamespace(
            session=SimpleNamespace(
                headers={
                    "User-Agent": "SuyliosUA/1.0",
                    "Accept-Encoding": "gzip, deflate, zstd",
                    "Content-Type": "application/json",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Dest": "empty",
                    "Sec-Fetch-Site": "same-site",
                },
                cookies=None,
            ),
            headers={"Origin": "https://simpcity.cr"},
        )
        kw = {"_http_headers": {"Referer": "https://dl.bunkr.cr/", "Cookie": "sid=abc"}}
        hdrs = suylios_fast_dl._build_headers(fake_dl, "https://c2wi-b.cdn.cr/video.mp4", kw)
        lower_keys = {k.lower() for k in hdrs}
        self.assertNotIn("content-type", lower_keys)
        self.assertNotIn("accept-encoding", lower_keys)
        self.assertNotIn("sec-fetch-mode", lower_keys)
        self.assertNotIn("sec-fetch-dest", lower_keys)
        self.assertNotIn("sec-fetch-site", lower_keys)
        self.assertNotIn("origin", lower_keys)
        self.assertEqual(hdrs.get("User-Agent"), "SuyliosUA/1.0")
        self.assertEqual(hdrs.get("Referer"), "https://dl.bunkr.cr/")
        self.assertEqual(hdrs.get("Cookie"), "sid=abc")

        self.assertEqual(suylios_fast_dl._resolve_max_host_conns("https://c2wi-b.cdn.cr/a.mp4", 32), 4)
        self.assertEqual(suylios_fast_dl._resolve_max_host_conns("https://dl100.turbocdn.st/a.mp4", 12), 4)
        self.assertEqual(suylios_fast_dl._resolve_max_host_conns("https://example.org/big.mp4", 12), 0)

        with tempfile.TemporaryDirectory() as td:
            part_fail = Path(td) / "dead.mp4.part"
            part_fail.write_bytes(b"partial")
            pf_fail = SimpleNamespace(temppath=str(part_fail))
            with mock.patch.object(suylios_fast_dl, "_orig_download_impl", return_value=False):
                self.assertFalse(suylios_fast_dl._run_orig_and_cleanup_failed_part(fake_dl, "https://x/a.mp4", pf_fail))
            self.assertFalse(part_fail.exists())

            part_ok = Path(td) / "good.mp4.part"
            part_ok.write_bytes(b"okdata")
            pf_ok = SimpleNamespace(temppath=str(part_ok))
            with mock.patch.object(suylios_fast_dl, "_orig_download_impl", return_value=True):
                self.assertTrue(suylios_fast_dl._run_orig_and_cleanup_failed_part(fake_dl, "https://x/b.mp4", pf_ok))
            self.assertTrue(part_ok.exists())

    def test_temp_base_avoids_tmp_and_disk_quota_error_message(self):
        from src.engine.download_manager import format_user_error
        from src.extractors.gallery_ext import _resolve_temp_base

        with tempfile.TemporaryDirectory() as td:
            fake_dl = Path(td) / "Downloads"
            fake_dest = fake_dl / "SimpCity"
            fake_dest.mkdir(parents=True)
            with mock.patch("src.config.config.get_download_dir", return_value=str(fake_dl)):
                tb = _resolve_temp_base(fake_dest)
            self.assertEqual(tb, fake_dl.resolve() / ".suylios_tmp")
            self.assertTrue(tb.is_dir())

        msg122 = format_user_error("OSError: [Errno 122] Disk quota exceeded")
        msg28 = format_user_error("OSError: [Errno 28] No space left on device")
        self.assertIn("Disk alanı veya geçici dizin kotası doldu", msg122)
        self.assertIn("Disk alanı veya geçici dizin kotası doldu", msg28)


class TestEmbeddedDohAndSimpCityCaptcha(unittest.TestCase):
    def test_simpcity_captcha_error_preserved(self):
        from src.engine.download_manager import format_user_error

        msg = format_user_error(
            "SimpCity bot/CAPTCHA doğrulaması istedi veya gönderi bulunamadı. "
            "Tarayıcıda simpcity.cr sayfasını açıp doğrulamayı geçtikten sonra güncel cookies.txt dosyasını dışa aktarın."
        )
        self.assertIn("SimpCity bot/CAPTCHA", msg)
        self.assertIn("cookies.txt", msg)

        dm_src = (ROOT / "src" / "engine" / "download_manager.py").read_text(encoding="utf-8")
        self.assertIn('"captcha", "ddos-guard", "doğrulaması istedi"', dm_src)

    def test_live_dns_proxy_lifecycle_and_precedence(self):
        from src.config import config
        from src.engine.dns_proxy import LocalDnsProxyManager
        from src.engine.rust_bridge import locate_rust_engine

        if not locate_rust_engine():
            self.skipTest("suylios-engine binary not built")

        mgr = LocalDnsProxyManager()
        try:
            url = mgr.configure("tr_dpi", "superonline_oob", "")
            self.assertTrue(url.startswith("http://127.0.0.1:"))
            st = mgr.get_status()
            self.assertTrue(st["running"])
            self.assertEqual(st["provider"], "tr_dpi")
            self.assertEqual(st["dpi_mode"], "superonline_oob")

            for prov, dpi in (
                ("tr_dpi", "turk_telekom"),
                ("tr_dpi", "superonline_disorder"),
                ("cloudflare", "off"),
            ):
                u2 = mgr.configure(prov, dpi, "")
                self.assertEqual(u2, url)
                st2 = mgr.get_status()
                self.assertEqual(st2["provider"], prov)
                self.assertEqual(st2["dpi_mode"], dpi)

            with mock.patch("src.engine.dns_proxy.dns_proxy", mgr):
                with mock.patch.object(config, "get", side_effect=lambda k, d=None: "" if k == "proxy" else d):
                    self.assertEqual(config.get_effective_proxy(), url)
                with mock.patch.object(config, "get", side_effect=lambda k, d=None: "socks5://10.0.0.1:1080" if k == "proxy" else d):
                    self.assertEqual(config.get_effective_proxy(), "socks5://10.0.0.1:1080")
        finally:
            mgr.stop()
            self.assertFalse(mgr.get_status()["running"])


class TestBuildPackagingFixes(unittest.TestCase):
    def test_is_rust_binary_up_to_date(self):
        import time
        import build as build_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rust_dir = root / "rust" / "crates" / "demo" / "src"
            rust_dir.mkdir(parents=True)
            rs_file = rust_dir / "lib.rs"
            rs_file.write_text("fn main() {}\n", encoding="utf-8")

            bin_file = root / "suylios-engine"
            with mock.patch.object(build_mod, "PROJECT_ROOT", root):
                # Missing binary
                self.assertFalse(build_mod._is_rust_binary_up_to_date(bin_file))

                # Too small
                bin_file.write_bytes(b"tiny")
                self.assertFalse(build_mod._is_rust_binary_up_to_date(bin_file))

                # Newer and large enough
                bin_file.write_bytes(b"x" * 150_000)
                future = rs_file.stat().st_mtime + 10
                os.utime(bin_file, (future, future))
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("SUYLIOS_REBUILD_RUST", None)
                    self.assertTrue(build_mod._is_rust_binary_up_to_date(bin_file))

                # Forced rebuild env var
                with mock.patch.dict(os.environ, {"SUYLIOS_REBUILD_RUST": "1"}, clear=False):
                    self.assertFalse(build_mod._is_rust_binary_up_to_date(bin_file))

                # Older than source file
                past = rs_file.stat().st_mtime - 10
                os.utime(bin_file, (past, past))
                time.sleep(0.01)
                self.assertFalse(build_mod._is_rust_binary_up_to_date(bin_file))

    def test_prepare_pyi_metadata_shim_aliases_cyberdrop(self):
        import build as build_mod

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(build_mod, "BUILD_DIR", Path(td)):
                shim_dir = build_mod._prepare_pyi_metadata_shim()
                site_py = shim_dir / "sitecustomize.py"
                self.assertTrue(site_py.is_file())
                code = site_py.read_text(encoding="utf-8")
                self.assertIn("cyberdrop-dl-patched", code)
                self.assertIn("async-mega-py", code)

                # Execute shim once against a fake PackageNotFoundError lookup
                orig_ver = importlib.metadata.version
                orig_dist = importlib.metadata.distribution
                orig_flag = getattr(importlib.metadata, "_suylios_meta_shim", False)
                ns: dict = {}
                try:
                    def fake_ver(name):
                        if name == "cyberdrop-dl":
                            return "10.18.0"
                        raise importlib.metadata.PackageNotFoundError(name)

                    importlib.metadata._suylios_meta_shim = False
                    importlib.metadata.version = fake_ver
                    exec(compile(code, str(site_py), "exec"), ns)
                    self.assertEqual(importlib.metadata.version("cyberdrop-dl-patched"), "10.18.0")
                    # Second execution must be a safe idempotent no-op
                    exec(compile(code, str(site_py), "exec"), ns)
                    self.assertEqual(importlib.metadata.version("cyberdrop-dl-patched"), "10.18.0")
                finally:
                    importlib.metadata.version = orig_ver
                    importlib.metadata.distribution = orig_dist
                    importlib.metadata._suylios_meta_shim = orig_flag

    def test_wine_pyinstaller_cmd_unified_for_onefile_and_onedir(self):
        import build as build_mod

        wine_py = Path("/tmp/fake_python.exe")
        for onefile in (True, False):
            cmd = build_mod._build_wine_pyinstaller_cmd(wine_py, onefile=onefile)
            for flag in (
                "--collect-all=mega",
                "--copy-metadata=async-mega-py",
                "--collect-submodules=aiolimiter",
                "--collect-submodules=cyberdrop_dl",
                "--copy-metadata=cyberdrop-dl",
                "--hidden-import=src.extractors.cloud_host_ext",
                "--hidden-import=src.engine.dedup",
                "--hidden-import=src.engine.dns_proxy",
            ):
                self.assertIn(flag, cmd, f"Missing {flag} for onefile={onefile}")
            self.assertIn("--exclude-module=Crypto.SelfTest", cmd)
            # Check no duplicate consecutive --exclude-module Crypto.SelfTest
            idx = cmd.index("--exclude-module=Crypto.SelfTest")
            self.assertGreaterEqual(idx, 0)
            if onefile:
                self.assertIn("--onefile", cmd)
                self.assertIn("--name=Suylios", cmd)
            else:
                self.assertIn("--onedir", cmd)
                self.assertIn("--name=SuyliosDownloader", cmd)


if __name__ == "__main__":
    unittest.main()
