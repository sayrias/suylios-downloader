#!/usr/bin/env python3
"""
Suylios Downloader - Master Derleme ve Paketleme Üssü
======================================================
Kullanım:
    python build.py portable   # Taşınabilir ZIP (Suylios-Portable.zip)
    python build.py setup      # Kurulum Sihirbazı (Suylios-Setup.exe)
    python build.py onefile    # Tek Dosya Standalone (Suylios / Suylios.exe)
    python build.py all        # Hepsini sırayla derle
"""

import os
import sys
import shutil
import subprocess
import zipfile
import platform
from pathlib import Path

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PROJECT_ROOT = Path(__file__).parent.resolve()
SRC_DIR      = PROJECT_ROOT / "src"
DIST_DIR     = PROJECT_ROOT / "dist"
BUILD_DIR    = PROJECT_ROOT / "build"
BIN_DIR      = PROJECT_ROOT / "bin"

IS_WINDOWS = os.name == "nt"
IS_LINUX   = sys.platform.startswith("linux")

# ──────────────────────────────────────────────
#  Build Log (konsol + dosya aynı anda)
# ──────────────────────────────────────────────
import datetime

class _TeeStream:
    """stdout/stderr'i hem konsola hem log dosyasına yazar."""
    def __init__(self, real_stream, log_file):
        self._real = real_stream
        self._log  = log_file
    def write(self, text):
        self._real.write(text)
        try:
            self._log.write(text)
            self._log.flush()
        except Exception:
            pass
    def flush(self):
        self._real.flush()
    def fileno(self):
        return self._real.fileno()

def _setup_log() -> Path:
    log_dir = BUILD_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    log_path = log_dir / f"build-{cmd}-{ts}.log"
    try:
        lf = open(log_path, "w", encoding="utf-8", errors="replace")
        sys.stdout = _TeeStream(sys.__stdout__, lf)
        sys.stderr = _TeeStream(sys.__stderr__, lf)
        print(f"[LOG] Build logu: {log_path}")
    except Exception:
        pass
    return log_path

_LOG_PATH = _setup_log()


_HOTFIX_PREPARED = False
_WINE_DEPS_VERIFIED = False


def _is_rust_binary_up_to_date(target_bin: Path) -> bool:
    """Hedef Rust ikilisi kaynaklardan yeniyse True döndür (SUYLIOS_REBUILD_RUST=1 ile zorla)."""
    if os.environ.get("SUYLIOS_REBUILD_RUST") == "1":
        return False
    if not target_bin.is_file() or target_bin.stat().st_size <= 100_000:
        return False
    bin_mtime = target_bin.stat().st_mtime
    rust_root = PROJECT_ROOT / "rust"
    if not rust_root.is_dir():
        return True
    for root, dirs, files in os.walk(rust_root):
        dirs[:] = [d for d in dirs if d not in ("target", ".git")]
        for fname in files:
            if fname.endswith(".rs") or fname in ("Cargo.toml", "Cargo.lock"):
                try:
                    if (Path(root) / fname).stat().st_mtime > bin_mtime:
                        return False
                except OSError:
                    return False
    return True


def _prepare_pyi_metadata_shim() -> Path:
    """PyInstaller alt süreçlerinin cyberdrop-dl / async-mega-py metadata uyuşmazlığını çözen shim."""
    shim_dir = BUILD_DIR / "_pyi_shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim_code = '''import importlib.metadata as _im

if not getattr(_im, "_suylios_meta_shim", False):
    _orig_version = _im.version
    _orig_distribution = _im.distribution
    _ALIASES = {
        "cyberdrop-dl-patched": ("cyberdrop-dl",),
        "cyberdrop_dl_patched": ("cyberdrop-dl",),
        "async-mega-py": ("async-mega.py",),
        "async-mega.py": ("async-mega-py",),
    }

    def _compat_version(name):
        try:
            return _orig_version(name)
        except _im.PackageNotFoundError:
            for alt in _ALIASES.get(name.lower(), ()):
                try:
                    return _orig_version(alt)
                except _im.PackageNotFoundError:
                    pass
            if name.lower() in _ALIASES:
                return "0.0.0"
            raise

    def _compat_distribution(name):
        try:
            return _orig_distribution(name)
        except _im.PackageNotFoundError:
            for alt in _ALIASES.get(name.lower(), ()):
                try:
                    return _orig_distribution(alt)
                except _im.PackageNotFoundError:
                    pass
            raise

    _im.version = _compat_version
    _im.distribution = _compat_distribution
    _im._suylios_meta_shim = True
'''
    (shim_dir / "sitecustomize.py").write_text(shim_code, encoding="utf-8")
    return shim_dir


def _ensure_rust_and_hotfixes(target: str = "host") -> None:
    """Derleme oncesinde hotfix manifestini ve hedef OS icin Rust hibrit motorunu hazirla.

    target: "host" | "linux" | "windows"
    Linux üzerinde target="windows" seçilirse x86_64-pc-windows-gnu ile
    bin/suylios-engine.exe çapraz derlenir (x86_64-w64-mingw32-gcc gerekir).
    """
    global _HOTFIX_PREPARED
    hotfix_script = PROJECT_ROOT / "hotfixes" / "tools" / "build_and_sign.py"
    if not _HOTFIX_PREPARED and hotfix_script.is_file():
        try:
            subprocess.run(
                [sys.executable, str(hotfix_script), "--out", str(PROJECT_ROOT / "hotfixes" / "dist")],
                cwd=str(PROJECT_ROOT),
                check=False,
            )
            _HOTFIX_PREPARED = True
        except Exception as e:
            print(f"[UYARI] Hotfix manifest hazirlama atlandi: {e}")

    want_windows = (target == "windows") or (target == "host" and IS_WINDOWS)
    rust_manifest = PROJECT_ROOT / "rust" / "Cargo.toml"
    exe_name = "suylios-engine.exe" if want_windows else "suylios-engine"
    target_bin = BIN_DIR / exe_name

    if _is_rust_binary_up_to_date(target_bin):
        print(f"[RUST] Güncel, yeniden derleme atlandı: {target_bin}")
        return

    cargo_bin = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / ("cargo.exe" if IS_WINDOWS else "cargo"))

    if not (rust_manifest.is_file() and Path(cargo_bin).exists()):
        if not target_bin.is_file():
            print(f"[UYARI] Rust (cargo) bulunamadı, {exe_name} derlenemedi.")
        return

    BIN_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [cargo_bin, "build", "--manifest-path", str(rust_manifest), "--release", "-p", "suylios-engine"]
    env = os.environ.copy()
    cargo_home_bin = str(Path.home() / ".cargo" / "bin")
    if cargo_home_bin not in env.get("PATH", ""):
        env["PATH"] = f"{cargo_home_bin}{os.pathsep}{env.get('PATH', '')}"
    if shutil.which("sccache"):
        env.setdefault("RUSTC_WRAPPER", "sccache")
        env.setdefault("CARGO_INCREMENTAL", "0")

    if want_windows and not IS_WINDOWS:
        # Linux -> Windows x64 çapraz derleme
        target_triple = "x86_64-pc-windows-gnu"
        mingw_gcc = shutil.which("x86_64-w64-mingw32-gcc")
        if not mingw_gcc:
            print("[UYARI] Windows çapraz derleme için x86_64-w64-mingw32-gcc bulunamadı.")
            return
        cmd += ["--target", target_triple]
        env["CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER"] = mingw_gcc
        built_bin = PROJECT_ROOT / "rust" / "target" / target_triple / "release" / "suylios-engine.exe"
        print("[RUST] Windows hedefi için çapraz derleniyor (x86_64-pc-windows-gnu)...")
    else:
        built_bin = PROJECT_ROOT / "rust" / "target" / "release" / exe_name
        print(f"[RUST] Rust Hibrit Motoru ({exe_name}) derleniyor...")

    res = subprocess.run(cmd, cwd=str(PROJECT_ROOT), env=env)
    if res.returncode == 0 and built_bin.is_file():
        shutil.copy2(built_bin, target_bin)
        if not want_windows:
            target_bin.chmod(0o755)
        print(f"[RUST] Hazir: {target_bin}")


# ──────────────────────────────────────────────
#  Uygulama meta
# ──────────────────────────────────────────────
def _get_app_version() -> str:
    try:
        text = (SRC_DIR / "main.py").read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if line.strip().startswith("APP_VERSION ="):
                return line.split("=")[1].strip().strip('"\'')
    except Exception:
        pass
    return "2.1.0"

APP_NAME      = "Suylios Downloader"
APP_VERSION   = _get_app_version()
APP_PUBLISHER = "Suylios"
APP_URL       = "https://github.com/sayrias/suylios-downloader"
APP_EXE       = "suylios.exe"
DEFAULT_DIR   = r"{localappdata}\Programs\Suylios Downloader"

# ──────────────────────────────────────────────
#  Inno Setup şablonu
# ──────────────────────────────────────────────
INFO_TR = """\
=========================================================
   Suylios Downloader - Kurulum Sihirbazına Hoş Geldiniz
=========================================================

Modern ve kullanıcı dostu indirme uygulaması.
YouTube, Gofile, SimpCity ve 1000+ platform desteği.

Kuruluma devam etmek için İleri butonuna tıklayın.
"""

INFO_EN = """\
=========================================================
   Welcome to Suylios Downloader Setup Wizard
=========================================================

Modern and user-friendly download application.
Supports YouTube, Gofile, SimpCity and 1000+ platforms.

Click Next to continue with the installation.
"""

INNO_SCRIPT_TEMPLATE = r"""
; ===============================================
;  Suylios Downloader - Inno Setup Script
; ===============================================

[Setup]
AppId={{{{B8E3F2A1-5D4C-4A3B-9F1E-7C2D6A8B5E4F}}}}
AppName={app_name}
AppVersion={app_version}
AppPublisher={app_publisher}
AppPublisherURL={app_url}
DefaultDirName={default_dir}
DefaultGroupName={app_name}
OutputDir={output_dir}
OutputBaseFilename=Suylios-Setup
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
SetupIconFile={icon_file}
UninstallDisplayName={app_name}
UninstallDisplayIcon={{app}}\{app_exe}

[Languages]
Name: "turkish"; MessagesFile: "compiler:Languages\Turkish.isl"; InfoBeforeFile: "{info_tr}"
Name: "english"; MessagesFile: "compiler:Default.isl"; InfoBeforeFile: "{info_en}"

[Tasks]
Name: "desktopicon"; Description: "Masaüstünde kısayol / Desktop shortcut"; GroupDescription: "Kısayollar:"

[Files]
Source: "{staging_dir}\{app_exe}"; DestDir: "{{app}}"; Flags: ignoreversion
Source: "{staging_dir}\_internal\*"; DestDir: "{{app}}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs; Attribs: hidden
Source: "{staging_dir}\bin\*"; DestDir: "{{app}}\bin"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "{staging_dir}\*"; DestDir: "{{app}}"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist

[INI]
Filename: "{{app}}\install_lang.ini"; Section: "Setup"; Key: "Language"; String: "tr"; Languages: turkish
Filename: "{{app}}\install_lang.ini"; Section: "Setup"; Key: "Language"; String: "en"; Languages: english
Filename: "{{app}}\installed_by_setup.flag"; Section: "Setup"; Key: "Installed"; String: "true"

[Icons]
Name: "{{autoprograms}}\{app_name}"; Filename: "{{app}}\{app_exe}"
Name: "{{autodesktop}}\{app_name}"; Filename: "{{app}}\{app_exe}"; Tasks: desktopicon

[Run]
Filename: "{{app}}\{app_exe}"; Description: "{app_name} Başlat"; Flags: nowait postinstall skipifsilent
"""

# ──────────────────────────────────────────────
#  Boyut optimizasyonu — büyük gereksiz modüller
# ──────────────────────────────────────────────
# gallery-dl 300+ extractor'ı içeriyor; hepsini hidden import yerine
# subprocess üzerinden çağırıyoruz zaten, bu yüzden collect-all yerine
# sadece gerekli alt paketleri alıyoruz.
EXCLUDES = [
    # Test / geliştirme araçları
    # NOT: distutils exclude edilmemeli - PyInstaller hook-distutils.py alias çakışması yapar!
    "unittest", "test", "tests", "pip",
    "setuptools", "pkg_resources", "_pytest",
    "Crypto.SelfTest",
    # Kullanılmayan Python stdlib
    "tkinter", "turtle", "idlelib", "lib2to3",
    "xmlrpc", "ftplib", "imaplib", "poplib", "smtplib",
    "telnetlib", "sndhdr", "sunau", "aifc", "wave",
    "colorsys", "antigravity", "cgi", "cgitb",
    # Jupyter / IPython
    "IPython", "ipykernel", "jupyter",
    # Scipy / numpy / pandas (kullanılmıyor)
    "scipy", "numpy", "pandas", "matplotlib",
    # Android / iOS (gallery-dl platform shim'leri)
    "webview.platforms.android",
    "webview.platforms.ios",
    "android",
]

HIDDEN_IMPORTS_WIN = [
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "clr",
    "pythonnet",
]

# Linux: SADECE GTK backend - Qt tamamen sistem paketine bırakılır
HIDDEN_IMPORTS_LINUX = [
    "webview.platforms.gtk",
    # webview.platforms.qt KASITLI olarak dahil edilmiyor:
    # PyQt6 sisteme yüklendiğinden bundle etmek gerekmez.
    # WebKit2GTK sistem kütpüphanesi olarak mevcut.
    "gi",
    "gi.repository",
    "gi.repository.Gtk",
    "gi.repository.WebKit2",
    "gi.repository.GLib",
]

# gallery-dl ve yt-dlp core (extractor listesi runtime'da dinamik yükleniyor,
# subprocess subcommand olarak çalıştığı için full collect gerekmez)
HIDDEN_IMPORTS_COMMON = [
    "gallery_dl",
    "gallery_dl.extractor",
    "gallery_dl.downloader",
    "gallery_dl.postprocessor",
    "yt_dlp",
    "yt_dlp.extractor",
    "cyberdrop_dl",
    "webview",
    "curl_cffi",
    "aiohttp",
    "aiofiles",
    "bs4",
    "lxml",
    "lxml.etree",
    "PIL",
    "pystray",
    "mutagen",
    # Mega.nz
    "mega",
    "mega.client",
    "mega.api",
    "mega.crypto",
    "mega.vault",
    "mega.core",
    "mega.download",
    "mega.data_structures",
    "mega.errors",
    "mega.filesystem",
    "mega.progress",
    "mega.utils",
    "aiolimiter",
    "yarl",
    "multidict",
    "frozenlist",
    "propcache",
    "aiohappyeyeballs",
    "Crypto",
    "Crypto.Cipher",
    "Crypto.Cipher.AES",
    "Crypto.Util",
    "Crypto.Util.Counter",
    # Local extractors & modules
    "requests",
    "zstandard",
    "src.extractors.cloud_host_ext",
    "src.extractors.mega_vault_patched",
    "src.engine.dedup",
    "src.engine.dns_proxy",
    "src.engine.rust_bridge",
    "src.engine.site_registry",
    "src.engine.smart_updater",
    "src.engine.ffmpeg_manager",
]


# ──────────────────────────────────────────────
#  Yardımcılar
# ──────────────────────────────────────────────
def ensure_pyinstaller():
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("[*] PyInstaller yükleniyor...")
        subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller"], check=True)

    # Python 3.14 setuptools hook yaması
    try:
        import PyInstaller.hooks
        hook_path = Path(PyInstaller.hooks.__file__).parent / "hook-setuptools.py"
        if hook_path.exists():
            content = hook_path.read_text(encoding="utf-8", errors="ignore")
            if "if setuptools_info.version < (71, 0):" in content:
                content = content.replace(
                    "if setuptools_info.version < (71, 0):",
                    "if setuptools_info.version and setuptools_info.version < (71, 0):",
                )
                hook_path.write_text(content, encoding="utf-8")
    except Exception as e:
        print(f"PyInstaller patch (görmezden gelindi): {e}")


def _size_mb(path: Path) -> str:
    try:
        return f"{path.stat().st_size / 1024 / 1024:.1f} MB"
    except Exception:
        return "?"


# Qt modülleri – PyInstaller'ın exclude-module ile tutamadıklarını
# sıkıştırma öncesinde doğrudan silerek boyutu düşürüyoruz.
_QT_EXCLUDES_DIRS = [
    # Qt Quick / QML / 3D (pywebview tarafından kullanılmıyor)
    "Qt6/qml",
    "Qt6/lib/libQt6Quick",
    "Qt6/lib/libQt6Qml",
    "Qt6/lib/libQt6Quick3D",
    "Qt6/lib/libQt6VirtualKeyboard",
    "Qt6/lib/libQt6Location",
    "Qt6/lib/libQt6Positioning",
    "Qt6/lib/libQt6Sensors",
    "Qt6/lib/libQt6Charts",
    "Qt6/lib/libQt6DataVisualization",
    "Qt6/lib/libQt6Designer",
    "Qt6/lib/libQt6ShaderTools",
    "Qt6/lib/libQt6Pdf",
    "Qt6/lib/libQt6Quick3DPhysics",
    # Qt platformları (xcb dışındakiler)
    "Qt6/plugins/platforms/libqeglfs",
    "Qt6/plugins/platforms/libqminimal",
    "Qt6/plugins/platforms/libqoffscreen",
    "Qt6/plugins/platforms/libqvnc",
    "Qt6/plugins/platforms/libqwasm",
    # Asset importers (3D sahne)
    "Qt6/plugins/assetimporters",
    "Qt6/plugins/sceneparsers",
    "Qt6/plugins/qmlls",
    # Translations (sadece tr ve en bırak)
    "Qt6/translations",
    # Qt6 Quick Styles
    "Qt6/qsci",
]

_QT_LARGE_LIBS = [
    # WebEngine kendi Chromium motorunu taşıyan devasa kütüphane - 195MB!
    # Linux'ta GTK kullanacağımız için bunlara ihtiyacımız yok, Portable'da sileceğiz.
    "libQt6WebEngineCore.so*",
    "libQt6WebEngineWidgets.so*",
    "libQt6WebChannel.so*",
    "libQt6WebEngineQuick.so*",
    # ICU data (çok büyük, sistem kütüphanesi olarak zaten var)
    "libicudata.so*",
    # ffmpeg benzeri codec kütüphaneleri (sisteme güveneceğiz)
    "libavcodec.so*",
    "libavformat.so*",
    "libavutil.so*",
]

# share/icons altındaki gereksiz tema klasörleri (~185 MB, 40000+ dosya)
# Bunlar Qt'nin kendi ikon setleri — uygulama hiç kullanmıyor.
_SHARE_ICON_EXCLUDES = [
    "breeze",        # 33 MB, 19000+ dosya
    "breeze-dark",   # 33 MB, 19000+ dosya
    "Breeze_Light",  # 46 MB
    "breeze_cursors", # 46 MB
    "Adwaita",       # 19 MB
    "AdwaitaLegacy", # 2 MB
]

# share/locale — sadece TR ve EN bırak; geri kalanı sil (~20 MB tasarruf)
_LOCALE_KEEP = {"tr", "en", "en_US", "en_GB", "C"}


def _strip_qt(search_root: Path) -> float:
    """Verilen dizin altındaki gereksiz Qt dosyalarını sil. Boyut tasarrufunu MB olarak döndür."""
    removed_mb = 0.0

    def _try_remove(p: Path):
        nonlocal removed_mb
        try:
            if not p.exists():
                return
            sz = p.stat().st_size if p.is_file() else sum(
                f.stat().st_size for f in p.rglob("*") if f.is_file()
            )
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            removed_mb += sz / 1024 / 1024
        except Exception:
            pass

    # 1) Qt Quick / QML / WebEngine dizinleri (prefix eşleşmesi ile)
    for match in list(search_root.rglob("*")):
        if not match.exists():
            continue
        m_str = str(match)
        if any(rel.replace("/", os.sep) in m_str for rel in _QT_EXCLUDES_DIRS):
            _try_remove(match)

    # 2) Büyük .so dosyaları
    for pattern in _QT_LARGE_LIBS:
        for match in search_root.rglob(pattern):
            if match.is_file():
                _try_remove(match)

    # 3) share/icons/breeze* ve Adwaita (~185 MB, 40000+ dosya)
    for icons_dir in search_root.rglob("icons"):
        if icons_dir.is_dir():
            for theme in _SHARE_ICON_EXCLUDES:
                candidate = icons_dir / theme
                if candidate.exists():
                    _try_remove(candidate)

    # 4) share/locale — sadece TR ve EN bırak, geri kalanı sil
    for locale_dir in search_root.rglob("locale"):
        if locale_dir.is_dir() and "share" in str(locale_dir):
            for lang_dir in list(locale_dir.iterdir()):
                if lang_dir.is_dir() and lang_dir.name not in _LOCALE_KEEP:
                    _try_remove(lang_dir)

    # 5) share/themes/Breeze* (~1 MB)
    for themes_dir in search_root.rglob("themes"):
        if themes_dir.is_dir():
            for theme in themes_dir.iterdir():
                if theme.is_dir() and theme.name.lower().startswith("breeze"):
                    _try_remove(theme)

    return removed_mb


def _strip_internal(directory: Path):
    """Onedir _internal içindeki gereksiz Qt/share dosyalarını temizler."""
    internal = directory / "_internal"
    target = internal if internal.exists() else directory
    removed_mb = _strip_qt(target)
    if removed_mb > 0:
        print(f"[*] Temizlik: -{removed_mb:.0f} MB tasarruf (Qt/icons/locale)")


def _build_pyinstaller(name: str, onefile: bool, workpath: Path) -> bool:
    """Ortak PyInstaller çağrısı. True döndürürse başarılı."""
    ensure_pyinstaller()
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    main_script = SRC_DIR / "main.py"
    icon_path   = SRC_DIR / "ui" / "icon.ico"
    sep = ";" if IS_WINDOWS else ":"

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--onefile" if onefile else "--onedir",
        "--windowed" if IS_WINDOWS else "--console",
        f"--name={name}",
        f"--add-data={SRC_DIR / 'ui'}{sep}ui",
        f"--distpath={DIST_DIR if onefile else BUILD_DIR}",
        f"--workpath={workpath}",
        f"--specpath={BUILD_DIR}",
        # UPX ile sıkıştır (varsa)
        "--upx-dir=/usr/bin" if shutil.which("upx") else "--noupx",
    ]

    # Exclude listesi
    for exc in EXCLUDES:
        cmd += ["--exclude-module", exc]

    # Linux'ta GTK backend kullandığımız için PyQt6'yı TAMAMEN dışlıyoruz (200MB tasarruf!).
    # Windows'ta ise sadece kullanılmayan WebEngine vb. dışlanıyor.
    qt_module_excludes = [
        "PyQt6",
        "PyQt6.QtWebEngineWidgets",
        "PyQt6.QtWebEngineCore",
        "PyQt6.QtWebEngineQuick",
        "PyQt6.QtWebChannel",
        "PyQt6.QtQuick",
        "PyQt6.QtQml",
        "PyQt6.QtQuickWidgets",
        "PyQt6.QtQuick3D",
        "PyQt6.Qt3DCore",
        "PyQt6.Qt3DRender",
        "PyQt6.Qt3DInput",
        "PyQt6.Qt3DLogic",
        "PyQt6.Qt3DAnimation",
        "PyQt6.Qt3DExtras",
        "PyQt6.QtDesigner",
        "PyQt6.QtMultimedia",
        "PyQt6.QtLocation",
        "PyQt6.QtPositioning",
        "PyQt6.QtSensors",
        "PyQt6.QtCharts",
        "PyQt6.QtPdf",
        "PyQt6.QtShaderTools",
        "PyQt6.QtSpatialAudio",
        "PyQt6.QtVirtualKeyboard",
        "PySide6",
    ] if not IS_WINDOWS else [
        "PyQt6.QtWebEngineWidgets",
        "PyQt6.QtWebEngineCore",
        "PyQt6.QtQuick", "PyQt6.QtQml",
        "PySide6",
    ]
    for qexc in qt_module_excludes:
        cmd += ["--exclude-module", qexc]

    # Hidden imports
    hidden = HIDDEN_IMPORTS_COMMON[:]
    if IS_WINDOWS:
        hidden += HIDDEN_IMPORTS_WIN
    else:
        hidden += HIDDEN_IMPORTS_LINUX

    for hi in hidden:
        cmd += ["--hidden-import", hi]

    # gallery-dl + yt-dlp: collect-submodules (binary değil python modülleri)
    cmd += [
        "--collect-submodules=gallery_dl",
        "--collect-submodules=yt_dlp",
        "--collect-data=gallery_dl",
        "--collect-data=yt_dlp",
        "--collect-submodules=cyberdrop_dl",
        "--collect-data=cyberdrop_dl",
        "--copy-metadata=cyberdrop-dl",
        "--collect-all=curl_cffi",
        "--collect-all=mega",
        "--copy-metadata=async-mega-py",
        "--collect-submodules=aiolimiter",
        "--collect-all=Crypto",
    ]

    # Webview: Linux'ta GTK-only (PyQt6 çekmemek için collect-all kullanmıyoruz)
    if IS_WINDOWS:
        cmd += ["--collect-all=webview"]
    else:
        # Sadece Python kaynak dosyalarını topla, PyQt6 backend hariç
        cmd += [
            "--collect-data=webview",
            "--collect-submodules=webview.platforms.gtk",
        ]

    # Windows'a özel
    if IS_WINDOWS:
        cmd += [
            "--collect-all=pythonnet",
            "--hidden-import=clr",
        ]

    _ensure_rust_and_hotfixes()

    json_sites_path = PROJECT_ROOT / "hotfixes" / "SUPPORTED_SITES.json"
    if not json_sites_path.exists():
        json_sites_path = PROJECT_ROOT / "SUPPORTED_SITES.json"
    if json_sites_path.exists():
        cmd.append(f"--add-data={json_sites_path}{sep}.")

    gdl_plugins_path = SRC_DIR / "extractors" / "gdl_plugins"
    if gdl_plugins_path.is_dir():
        cmd.append(f"--add-data={gdl_plugins_path}{sep}src/extractors/gdl_plugins")

    hotfixes_path = PROJECT_ROOT / "hotfixes"
    if hotfixes_path.is_dir():
        cmd.append(f"--add-data={hotfixes_path}{sep}hotfixes")

    rust_engine_path = BIN_DIR / ("suylios-engine.exe" if IS_WINDOWS else "suylios-engine")
    if onefile and rust_engine_path.is_file():
        cmd.append(f"--add-binary={rust_engine_path}{sep}bin")

    ffmpeg_path = BIN_DIR / ("ffmpeg.exe" if IS_WINDOWS else "ffmpeg")
    if onefile and ffmpeg_path.exists():
        cmd.append(f"--add-binary={ffmpeg_path}{sep}bin")

    if icon_path.exists() and IS_WINDOWS:
        cmd.append(f"--icon={icon_path}")

    cmd.append(str(main_script))

    shim_dir = _prepare_pyi_metadata_shim()
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{shim_dir}{os.pathsep}{existing_pp}" if existing_pp else str(shim_dir)
    res = subprocess.run(cmd, cwd=str(PROJECT_ROOT), env=env)
    return res.returncode == 0


# ──────────────────────────────────────────────
#  1. Taşınabilir ZIP
# ──────────────────────────────────────────────
def build_onedir() -> Path:
    build_out = BUILD_DIR / "SuyliosDownloader"

    # Önbellek kontrolü
    exe_name = "SuyliosDownloader.exe" if IS_WINDOWS else "SuyliosDownloader"
    if build_out.exists() and (build_out / exe_name).exists():
        print("[*] Önbellekten kullanılıyor: onedir derlemesi mevcut.")
        return build_out
    # Temiz build için önbelleği sil
    if build_out.exists():
        shutil.rmtree(build_out)

    print("[*] PyInstaller onedir derleniyor...")
    ok = _build_pyinstaller("SuyliosDownloader", onefile=False,
                             workpath=BUILD_DIR / "temp")
    if not ok:
        print("[HATA] Derleme başarısız!")
        sys.exit(1)

    _strip_internal(build_out)
    return build_out


def _package_portable_dir(build_out: Path, is_windows_target: bool):
    """Hazır onedir klasöründen Suylios-Portable.zip üret (Linux veya Windows hedefi)."""
    exe_name = "SuyliosDownloader.exe" if is_windows_target else "SuyliosDownloader"
    portable_dir = DIST_DIR / "Suylios-Portable"
    if portable_dir.exists():
        shutil.rmtree(portable_dir)
    portable_dir.mkdir(parents=True, exist_ok=True)

    try:
        for item in build_out.iterdir():
            dst = portable_dir / item.name
            if item.is_dir():
                shutil.copytree(item, dst, symlinks=True, ignore_dangling_symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dst)

        if not is_windows_target:
            _strip_internal(portable_dir)

        old = portable_dir / exe_name
        new = portable_dir / ("suylios.exe" if is_windows_target else "suylios")
        if old.exists() and not new.exists():
            os.rename(old, new)
            if not is_windows_target:
                new.chmod(0o755)

        (portable_dir / "Downloads").mkdir(exist_ok=True)
        (portable_dir / "data").mkdir(exist_ok=True)
        (portable_dir / "portable.flag").write_text("Suylios Portable Mode", encoding="utf-8")

        if not is_windows_target:
            launcher = portable_dir / "baslat.sh"
            launcher.write_text(
                '#!/usr/bin/env bash\n'
                'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
                'exec "$SCRIPT_DIR/suylios" "$@"\n',
                encoding="utf-8"
            )
            launcher.chmod(0o755)

        portable_bin = portable_dir / "bin"
        portable_bin.mkdir(exist_ok=True)
        target_bins = ("ffmpeg.exe", "suylios-engine.exe") if is_windows_target else ("ffmpeg", "suylios-engine")
        for bname in target_bins:
            src = BIN_DIR / bname
            if src.exists():
                dst_b = portable_bin / bname
                shutil.copy2(src, dst_b)
                if not is_windows_target:
                    dst_b.chmod(0o755)

        zip_path = DIST_DIR / "Suylios-Portable.zip"
        if zip_path.exists():
            zip_path.unlink()
        print("[*] ZIP sıkıştırılıyor (compresslevel=6)...")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for root, _, files in os.walk(portable_dir):
                for file in files:
                    fp = Path(root) / file
                    if not fp.exists() and fp.is_symlink():
                        continue
                    arcname = Path("Suylios-Portable") / fp.relative_to(portable_dir)
                    zf.write(fp, arcname)

        label = "Windows" if is_windows_target else "Linux"
        print(f"[TAMAM] {label} Taşınabilir ZIP: {zip_path} ({_size_mb(zip_path)})")
    except Exception as exc:
        print(f"[HATA] Portable ZIP oluşturulamadı: {exc}")
        raise
    finally:
        shutil.rmtree(portable_dir, ignore_errors=True)


def build_portable_linux():
    print("\n" + "="*60)
    print("  1. Linux Taşınabilir ZIP Paketi (Suylios-Portable.zip)")
    print("="*60)
    build_out = BUILD_DIR / "SuyliosDownloader"
    if build_out.exists() and (build_out / "SuyliosDownloader").exists():
        print("[*] Linux onedir önbelleği kullanılıyor (yeniden derleme atlandı).")
    else:
        print("[*] Portable için Linux onedir derleniyor...")
        build_out = build_onedir()
    _package_portable_dir(build_out, is_windows_target=False)


def build_portable_windows():
    print("\n" + "="*60)
    print("  1. Windows Taşınabilir ZIP Paketi (Suylios-Portable.zip)")
    print("="*60)
    if IS_WINDOWS:
        build_out = build_onedir()
        _package_portable_dir(build_out, is_windows_target=True)
        return

    wine_py = find_wine_python()
    if not wine_py:
        print("[UYARI] Wine Python bulunamadı; Linux Portable ZIP üretiliyor...")
        build_portable_linux()
        return

    wine_out_dir = BUILD_DIR / "SuyliosDownloader"
    if wine_out_dir.exists() and (wine_out_dir / "SuyliosDownloader.exe").exists():
        print("[*] Windows onedir önbelleği kullanılıyor (yeniden derleme atlandı).")
    else:
        print("[*] Windows Portable için Wine onedir derleniyor...")
        if not _build_wine_pyinstaller(wine_py, onefile=False):
            print("[HATA] Windows Portable için Wine onedir derlemesi başarısız.")
            sys.exit(1)
    _package_portable_dir(wine_out_dir, is_windows_target=True)


def build_portable():
    if IS_WINDOWS or find_wine_python():
        build_portable_windows()
    else:
        build_portable_linux()


# ──────────────────────────────────────────────
#  2. Kurulum Sihirbazı
# ──────────────────────────────────────────────
def find_inno_setup() -> Path | None:
    # Windows native yollar
    local = os.environ.get("LOCALAPPDATA", "")
    for p in [
        Path(local) / "Programs" / "Inno Setup 6" / "ISCC.exe",
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
    ]:
        if p.exists():
            return p
    found = shutil.which("ISCC")
    if found:
        return Path(found)
    # Linux'ta Wine içinde ara
    if IS_LINUX:
        home = Path.home()
        for wine_path in [
            home / ".wine/drive_c/Program Files (x86)/Inno Setup 6/ISCC.exe",
            home / ".wine/drive_c/Program Files/Inno Setup 6/ISCC.exe",
        ]:
            if wine_path.exists():
                return wine_path  # Caller wine prefix ile çağırır
    return None


def _run_inno(iss_path: Path):
    """Inno Setup'ı doğru ortamda çalıştır (native veya Wine)."""
    iscc = find_inno_setup()
    if not iscc:
        return False
    if IS_LINUX and ".wine" in str(iscc):
        # Wine path'ini Windows formatına çevir
        win_path = str(iscc).replace(str(Path.home() / ".wine/drive_c"), "C:").replace("/", "\\")
        win_iss  = str(iss_path).replace(str(Path.home() / ".wine/drive_c"), "C:").replace("/", "\\")
        res = subprocess.run(["wine", "C:\\Program Files (x86)\\Inno Setup 6\\ISCC.exe", win_iss])
    else:
        res = subprocess.run([str(iscc), str(iss_path)])
    return res.returncode == 0


def find_wine_python() -> Path | None:
    candidates = [
        Path.home() / ".wine/drive_c/Python313/python.exe",
        Path.home() / ".wine/drive_c/Python312/python.exe",
        Path.home() / ".wine/drive_c/Python311/python.exe",
        Path.home() / ".wine/drive_c/Python310/python.exe",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def _build_setup_windows(build_out: Path):
    """Windows veya Wine+Inno ile setup.exe üret."""
    iscc = find_inno_setup()
    if not iscc:
        print("[UYARI] Inno Setup bulunamadı!")
        if IS_LINUX:
            print("        Linux'ta Setup.exe için: sudo dnf install wine && winetricks iscc")
        return

    staging_dir = DIST_DIR / "setup-staging"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    for item in build_out.iterdir():
        dst = staging_dir / item.name
        (shutil.copytree if item.is_dir() else shutil.copy2)(item, dst, **({"dirs_exist_ok": True} if item.is_dir() else {}))

    for old_name in ("SuyliosDownloader.exe", "SuyliosDownloader"):
        old = staging_dir / old_name
        if old.exists() and not (staging_dir / "suylios.exe").exists():
            os.rename(old, staging_dir / "suylios.exe")

    staging_bin = staging_dir / "bin"
    staging_bin.mkdir(exist_ok=True)
    for bname in ("ffmpeg.exe", "suylios-engine.exe"):
        src = BIN_DIR / bname
        if src.exists():
            shutil.copy2(src, staging_bin / bname)

    icon_file    = SRC_DIR / "ui" / "icon.ico"
    info_tr_file = BUILD_DIR / "info_tr.txt"
    info_en_file = BUILD_DIR / "info_en.txt"
    info_tr_file.write_text(INFO_TR, encoding="utf-8")
    info_en_file.write_text(INFO_EN, encoding="utf-8")

    # Inno Setup için Wine ve Türkçe karakter sorununu (Masaüstü) önlemek adına göreceli Windows yolları
    rel_staging_dir = "dist\\setup-staging"
    rel_output_dir  = "dist"
    rel_info_tr     = "build\\info_tr.txt"
    rel_info_en     = "build\\info_en.txt"
    rel_icon_file   = "src\\ui\\icon.ico" if icon_file.exists() else ""

    iss = INNO_SCRIPT_TEMPLATE.format(
        app_name=APP_NAME, app_version=APP_VERSION,
        app_publisher=APP_PUBLISHER, app_url=APP_URL, app_exe=APP_EXE,
        default_dir=DEFAULT_DIR, output_dir=rel_output_dir,
        staging_dir=rel_staging_dir,
        info_tr=rel_info_tr, info_en=rel_info_en,
        icon_file=rel_icon_file,
    )
    iss_path = PROJECT_ROOT / "suylios_setup.iss"
    iss_path.write_text(iss, encoding="utf-8")

    print("[*] Inno Setup derleniyor...")
    if IS_LINUX and not IS_WINDOWS:
        cmd = ["wine", str(iscc), "suylios_setup.iss"]
    else:
        cmd = [str(iscc), "suylios_setup.iss"]
    res = subprocess.run(cmd, cwd=str(PROJECT_ROOT))
    shutil.rmtree(staging_dir, ignore_errors=True)

    if res.returncode == 0:
        out = DIST_DIR / "Suylios-Setup.exe"
        if out.exists():
            print(f"[TAMAM] Setup EXE: {out} ({_size_mb(out)})")


def _to_wine_path(p: Path) -> str:
    return "Z:" + str(p).replace("/", "\\")


def _wine_env_with_shim(shim_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    win_shim = _to_wine_path(shim_dir)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{win_shim};{existing}" if existing else win_shim
    return env


def _ensure_wine_deps(wine_py: Path) -> None:
    """Wine Python içindeki tüm gerekli paketleri tek seferde kontrol edip eksikleri kur."""
    global _WINE_DEPS_VERIFIED
    if _WINE_DEPS_VERIFIED:
        return

    shim_dir = _prepare_pyi_metadata_shim()
    env = _wine_env_with_shim(shim_dir)
    checks = [
        ("PyInstaller", "pyinstaller"),
        ("webview", "pywebview"),
        ("pythonnet", "pythonnet"),
        ("yt_dlp", "yt-dlp"),
        ("gallery_dl", "gallery-dl"),
        ("cyberdrop_dl", "cyberdrop-dl"),
        ("requests", "requests"),
        ("curl_cffi", "curl_cffi"),
        ("aiohttp", "aiohttp"),
        ("aiofiles", "aiofiles"),
        ("pystray", "pystray"),
        ("PIL", "pillow"),
        ("lxml", "lxml"),
        ("bs4", "beautifulsoup4"),
        ("mutagen", "mutagen"),
        ("mega", "async-mega-py"),
        ("aiolimiter", "aiolimiter"),
        ("Crypto", "pycryptodome"),
    ]
    probe = (
        "import importlib, json\n"
        f"checks = {checks!r}\n"
        "missing = []\n"
        "for mod, pkg in checks:\n"
        "    try:\n"
        "        importlib.import_module(mod)\n"
        "    except Exception:\n"
        "        missing.append(pkg)\n"
        "print('MISSING_PKGS:' + json.dumps(missing))\n"
    )
    res = subprocess.run(
        ["wine", str(wine_py), "-c", probe],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(PROJECT_ROOT),
    )
    missing: list[str] = []
    for line in (res.stdout or "").splitlines():
        if line.startswith("MISSING_PKGS:"):
            try:
                import json
                missing = json.loads(line.split("MISSING_PKGS:", 1)[1].strip())
            except Exception:
                pass
    if missing:
        print(f"[INFO] Wine Python eksik paketleri yükleniyor: {', '.join(missing)}")
        subprocess.run(
            ["wine", str(wine_py), "-m", "pip", "install", "--quiet", *missing],
            cwd=str(PROJECT_ROOT),
            env=env,
        )
    else:
        print("[INFO] Wine Python bağımlılıkları tam (kurulum atlandı).")
    _WINE_DEPS_VERIFIED = True


def _build_wine_pyinstaller_cmd(wine_py: Path, onefile: bool) -> list[str]:
    """Windows onefile ve onedir için birleştirilmiş, eksiksiz Wine PyInstaller komutu."""
    wine_src_ui = "..\\src\\ui"
    wine_main   = "src\\main.py"
    wine_icon   = "..\\src\\ui\\icon.ico"
    wine_json   = "..\\hotfixes\\SUPPORTED_SITES.json"

    name = "Suylios" if onefile else "SuyliosDownloader"
    distpath = "dist" if onefile else "build"
    workpath = "build\\temp_wine_onefile" if onefile else "build\\temp_wine_setup"

    cmd = [
        "wine", str(wine_py), "-m", "PyInstaller",
        "--noconfirm",
        "--onefile" if onefile else "--onedir",
        "--windowed",
        f"--name={name}",
        f"--icon={wine_icon}",
        f"--add-data={wine_src_ui};ui",
    ]
    if (PROJECT_ROOT / "hotfixes" / "SUPPORTED_SITES.json").exists():
        cmd += [f"--add-data={wine_json};."]
    if (PROJECT_ROOT / "hotfixes").is_dir():
        cmd += ["--add-data=..\\hotfixes;hotfixes"]
    if (SRC_DIR / "extractors" / "gdl_plugins").is_dir():
        cmd += ["--add-data=..\\src\\extractors\\gdl_plugins;src/extractors/gdl_plugins"]

    if onefile:
        if (BIN_DIR / "suylios-engine.exe").is_file():
            cmd += ["--add-binary=..\\bin\\suylios-engine.exe;bin"]
        if (BIN_DIR / "ffmpeg.exe").is_file():
            cmd += ["--add-binary=..\\bin\\ffmpeg.exe;bin"]

    cmd += [
        "--collect-submodules=gallery_dl",
        "--collect-data=gallery_dl",
        "--collect-submodules=yt_dlp",
        "--collect-data=yt_dlp",
        "--collect-submodules=cyberdrop_dl",
        "--collect-data=cyberdrop_dl",
        "--copy-metadata=cyberdrop-dl",
        "--collect-all=webview",
        "--collect-all=pythonnet",
        "--collect-all=curl_cffi",
        "--collect-all=mega",
        "--copy-metadata=async-mega-py",
        "--collect-submodules=aiolimiter",
        "--collect-all=Crypto",
    ]

    for hi in HIDDEN_IMPORTS_COMMON + HIDDEN_IMPORTS_WIN:
        cmd += [f"--hidden-import={hi}"]

    win_excludes = list(EXCLUDES) + [
        "PyQt6",
        "PyQt6.QtWebEngineWidgets",
        "PyQt6.QtWebEngineCore",
        "PyQt6.QtQuick",
        "PyQt6.QtQml",
        "PySide6",
    ]
    seen_exc: set[str] = set()
    for exc in win_excludes:
        if exc not in seen_exc:
            seen_exc.add(exc)
            cmd += [f"--exclude-module={exc}"]

    cmd += [
        f"--distpath={distpath}",
        f"--workpath={workpath}",
        "--specpath=build",
        wine_main,
    ]
    return cmd


def _build_wine_pyinstaller(wine_py: Path, onefile: bool) -> bool:
    """Wine PyInstaller ile Windows onedir veya onefile çıktısı üret."""
    _ensure_rust_and_hotfixes(target="windows")
    _ensure_wine_deps(wine_py)
    shim_dir = _prepare_pyi_metadata_shim()
    env = _wine_env_with_shim(shim_dir)

    if onefile:
        DIST_DIR.mkdir(parents=True, exist_ok=True)
        (BUILD_DIR / "temp_wine_onefile").mkdir(parents=True, exist_ok=True)
    else:
        shutil.rmtree(BUILD_DIR / "SuyliosDownloader", ignore_errors=True)
        (BUILD_DIR / "temp_wine_setup").mkdir(parents=True, exist_ok=True)

    cmd = _build_wine_pyinstaller_cmd(wine_py, onefile=onefile)
    res = subprocess.run(cmd, cwd=str(PROJECT_ROOT), env=env)

    # Wine exit code is unreliable – verify the actual output artifact
    if onefile:
        out_exe = DIST_DIR / "Suylios.exe"
        ok = out_exe.is_file() and out_exe.stat().st_size > 1_000_000
        if ok:
            print(f"[TAMAM] Windows EXE: {out_exe} ({_size_mb(out_exe)})")
        else:
            print(f"[HATA] Wine onefile derleme başarısız (exit={res.returncode}). {out_exe} bulunamadı.")
        return ok

    wine_out_dir = BUILD_DIR / "SuyliosDownloader"
    ok = (wine_out_dir / "SuyliosDownloader.exe").is_file()
    if ok:
        print(f"[OK] Wine onedir derleme tamamlandı: {wine_out_dir}")
    else:
        print(f"[HATA] Wine onedir derleme başarısız (exit={res.returncode}). {wine_out_dir} bulunamadı.")
    return ok


def build_win_onefile():
    if IS_WINDOWS:
        build_onefile()
        return

    print("\n" + "="*60)
    print("  3. Windows Tek Dosya EXE (dist/Suylios.exe)")
    print("="*60)
    wine_py = find_wine_python()
    if not wine_py:
        print("[HATA] Wine Python bulunamadı; Suylios.exe derlenemedi.")
        sys.exit(1)
    if not _build_wine_pyinstaller(wine_py, onefile=True):
        sys.exit(1)


def build_setup():
    print("\n" + "="*60)
    print("  2. Kurulum Sihirbazı (Suylios-Setup.exe)")
    print("="*60)

    if IS_LINUX:
        wine_py = find_wine_python()
        if wine_py:
            print(f"[INFO] Wine Python bulundu: {wine_py}")
            wine_out_dir = BUILD_DIR / "SuyliosDownloader"
            if wine_out_dir.exists() and (wine_out_dir / "SuyliosDownloader.exe").exists():
                print("[*] Windows onedir önbelleği kullanılıyor (yeniden derleme atlandı).")
                ok = True
            else:
                print("[*] Wine ile Windows onedir derleniyor...")
                ok = _build_wine_pyinstaller(wine_py, onefile=False)
            if ok:
                _build_setup_windows(wine_out_dir)
            else:
                print("  İpucu: Wine Python'da gerekli kütüphaneler kurulu mu?")
                print("  wine C:\\Python313\\python.exe -m pip install pyinstaller pywebview yt-dlp gallery-dl")
                sys.exit(1)
        else:
            print("[UYARI] Wine Python bulunamadı. Mevcut Linux derlemesinden setup.exe oluşturuluyor...")
            build_out = build_onedir()
            _build_setup_windows(build_out)
    else:
        build_out = build_onedir()
        _build_setup_windows(build_out)


# ──────────────────────────────────────────────
#  3. Linux AppImage / Tek Dosya Standalone
# ──────────────────────────────────────────────
def _ensure_appimage_runtime() -> Path | None:
    """Official AppImage Type 2 runtime dosyasını önbellekten döndür veya indir."""
    cache_dir = Path.home() / ".cache" / "suylios"
    cache_dir.mkdir(parents=True, exist_ok=True)
    runtime_path = cache_dir / "appimage-runtime-x86_64"
    if runtime_path.is_file() and runtime_path.stat().st_size > 50_000:
        return runtime_path

    url = "https://github.com/AppImage/type2-runtime/releases/latest/download/runtime-x86_64"
    print("[*] AppImage Type-2 runtime indiriliyor...")
    try:
        import urllib.request
        tmp_rt = cache_dir / "runtime-x86_64.tmp"
        urllib.request.urlretrieve(url, str(tmp_rt))
        head = tmp_rt.read_bytes()[:12]
        if b"AI\x02" in head or head.startswith(b"\x7fELF"):
            tmp_rt.replace(runtime_path)
            runtime_path.chmod(0o755)
            return runtime_path
        tmp_rt.unlink(missing_ok=True)
    except Exception as exc:
        print(f"[UYARI] AppImage runtime indirilemedi: {exc}")
    return None


def _export_png_icon(dst_png: Path) -> None:
    """src/ui/icon.ico dosyasını 256x256 PNG ikon olarak dışa aktar."""
    ico_path = SRC_DIR / "ui" / "icon.ico"
    try:
        from PIL import Image
        if ico_path.is_file():
            img = Image.open(str(ico_path)).convert("RGBA").resize((256, 256))
            img.save(str(dst_png), format="PNG")
            return
    except Exception as exc:
        print(f"[UYARI] İkon PNG dönüştürme atlandı: {exc}")


def build_appimage():
    """Linux için gerçek Type-2 AppImage (dist/Suylios-Linux.AppImage) üret."""
    print("\n" + "="*60)
    print("  3. Linux AppImage Paketi (Suylios-Linux.AppImage)")
    print("="*60)

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    legacy_noext = DIST_DIR / "Suylios-Linux"
    if legacy_noext.exists() and legacy_noext.is_file():
        legacy_noext.unlink()

    build_out = build_onedir()
    appdir = BUILD_DIR / "AppDir"
    if appdir.exists():
        shutil.rmtree(appdir)

    usr_bin = appdir / "usr" / "bin"
    usr_bin.mkdir(parents=True, exist_ok=True)

    for item in build_out.iterdir():
        dst = usr_bin / item.name
        if item.is_dir():
            shutil.copytree(item, dst, symlinks=True, ignore_dangling_symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst)

    old_exe = usr_bin / "SuyliosDownloader"
    new_exe = usr_bin / "suylios"
    if old_exe.exists() and not new_exe.exists():
        old_exe.rename(new_exe)
    if new_exe.exists():
        new_exe.chmod(0o755)

    # Linux bin/ (suylios-engine ve varsa ffmpeg)
    app_bin = usr_bin / "bin"
    app_bin.mkdir(exist_ok=True)
    for bname in ("suylios-engine", "ffmpeg"):
        src_b = BIN_DIR / bname
        if src_b.is_file():
            dst_b = app_bin / bname
            shutil.copy2(src_b, dst_b)
            dst_b.chmod(0o755)

    # DesktopEntry + PNG Icon
    desktop_file = appdir / "suylios-downloader.desktop"
    desktop_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Suylios Downloader\n"
        "Comment=Modern Hibrit Medya ve Dosya Indirme Yoneticisi\n"
        "Exec=suylios\n"
        "Icon=suylios-downloader\n"
        "Terminal=false\n"
        "Categories=Network;FileTransfer;\n",
        encoding="utf-8",
    )
    apps_dir = appdir / "usr" / "share" / "applications"
    apps_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(desktop_file, apps_dir / "suylios-downloader.desktop")

    if shutil.which("desktop-file-validate"):
        subprocess.run(["desktop-file-validate", str(desktop_file)], check=False)

    icon_png = appdir / "suylios-downloader.png"
    _export_png_icon(icon_png)
    if icon_png.is_file():
        shutil.copy2(icon_png, appdir / ".DirIcon")
        hicolor = appdir / "usr" / "share" / "icons" / "hicolor" / "256x256" / "apps"
        hicolor.mkdir(parents=True, exist_ok=True)
        shutil.copy2(icon_png, hicolor / "suylios-downloader.png")

    # AppRun
    apprun = appdir / "AppRun"
    apprun.write_text(
        "#!/usr/bin/env bash\n"
        'HERE="$(dirname "$(readlink -f "${0}")")"\n'
        'export GDK_BACKEND="${GDK_BACKEND:-x11}"\n'
        'export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"\n'
        'export WEBKIT_DMABUF_RENDERER_FORCE_SHM="${WEBKIT_DMABUF_RENDERER_FORCE_SHM:-1}"\n'
        'exec "$HERE/usr/bin/suylios" "$@"\n',
        encoding="utf-8",
    )
    apprun.chmod(0o755)

    out_appimage = DIST_DIR / "Suylios-Linux.AppImage"
    if out_appimage.exists():
        out_appimage.unlink()

    appimagetool = shutil.which("appimagetool")
    if appimagetool:
        env = os.environ.copy()
        env["ARCH"] = "x86_64"
        res = subprocess.run([appimagetool, str(appdir), str(out_appimage)], env=env)
        if res.returncode == 0 and out_appimage.is_file():
            out_appimage.chmod(0o755)
            print(f"[TAMAM] Linux AppImage: {out_appimage} ({_size_mb(out_appimage)})")
            return

    mksquashfs = shutil.which("mksquashfs")
    runtime = _ensure_appimage_runtime() if mksquashfs else None
    if mksquashfs and runtime:
        sqfs_path = BUILD_DIR / "suylios.squashfs"
        if sqfs_path.exists():
            sqfs_path.unlink()
        print("[*] AppImage SquashFS paketleniyor (zstd)...")
        res = subprocess.run(
            [mksquashfs, str(appdir), str(sqfs_path), "-root-owned", "-noappend", "-comp", "zstd", "-no-progress"],
            check=False,
        )
        if res.returncode != 0 or not sqfs_path.is_file():
            # zstd desteklemiyorsa gzip'e düş
            res = subprocess.run(
                [mksquashfs, str(appdir), str(sqfs_path), "-root-owned", "-noappend", "-comp", "gzip", "-no-progress"],
                check=False,
            )
        if res.returncode == 0 and sqfs_path.is_file():
            with open(out_appimage, "wb") as out_f:
                out_f.write(runtime.read_bytes())
                with open(sqfs_path, "rb") as sq_f:
                    shutil.copyfileobj(sq_f, out_f, 1024 * 1024)
            out_appimage.chmod(0o755)
            print(f"[TAMAM] Linux AppImage: {out_appimage} ({_size_mb(out_appimage)})")
            return

    # Çevrimdışı yedek: tek dosya .bin (hiçbir zaman uzantısız kalmaz)
    print("[UYARI] AppImage araçları bulunamadı, .bin tek dosya yedeğine düşülüyor...")
    workpath = BUILD_DIR / "temp_onefile"
    if _build_pyinstaller("Suylios-Linux", onefile=True, workpath=workpath):
        raw_out = DIST_DIR / "Suylios-Linux"
        bin_out = DIST_DIR / "Suylios-Linux.bin"
        if raw_out.exists():
            raw_out.replace(bin_out)
            bin_out.chmod(0o755)
            print(f"[TAMAM] Linux Tek Dosya: {bin_out} ({_size_mb(bin_out)})")


def build_onefile():
    if not IS_WINDOWS:
        build_appimage()
        return

    print("\n" + "="*60)
    print("  3. Tek Dosya Standalone (Windows .exe)")
    print("="*60)

    workpath = BUILD_DIR / "temp_onefile"
    out_name = "Suylios"
    ok = _build_pyinstaller(out_name, onefile=True, workpath=workpath)
    if ok:
        out = DIST_DIR / f"{out_name}.exe"
        if out.exists():
            size_before = out.stat().st_size / 1024 / 1024
            print(f"[TAMAM] Tek Dosya: {out} ({size_before:.1f} MB)")

            if shutil.which("upx"):
                print("[*] UPX sıkıştırması uygulanıyor...")
                try:
                    subprocess.run(["upx", "--best", "--lzma", str(out)],
                                   capture_output=True, timeout=300)
                    size_after = out.stat().st_size / 1024 / 1024
                    print(f"[*] UPX sonrası: {size_after:.1f} MB "
                          f"(tasarruf: {size_before - size_after:.1f} MB)")
                except Exception:
                    pass


# ──────────────────────────────────────────────
#  Temizlik
# ──────────────────────────────────────────────
def clean_temp():
    print("[*] Geçici derleme dosyaları temizleniyor...")
    shutil.rmtree(BUILD_DIR / "temp", ignore_errors=True)
    shutil.rmtree(BUILD_DIR / "temp_onefile", ignore_errors=True)
    shutil.rmtree(BUILD_DIR / "temp_wine_setup", ignore_errors=True)
    shutil.rmtree(BUILD_DIR / "temp_wine_onefile", ignore_errors=True)
    shutil.rmtree(BUILD_DIR / "_pyi_shim", ignore_errors=True)
    shutil.rmtree(BUILD_DIR / "AppDir", ignore_errors=True)
    shutil.rmtree(BUILD_DIR / "SuyliosDownloader", ignore_errors=True)
    shutil.rmtree(DIST_DIR / "setup-staging", ignore_errors=True)
    for f in (
        *PROJECT_ROOT.glob("*.spec"),
        *BUILD_DIR.glob("*.spec"),
        BUILD_DIR / "info_tr.txt",
        BUILD_DIR / "info_en.txt",
        BUILD_DIR / "suylios.squashfs",
        PROJECT_ROOT / "suylios_setup.iss",
    ):
        try:
            f.unlink(missing_ok=True)
        except Exception:
            pass


# ──────────────────────────────────────────────
#  Main
# ──────────────────────────────────────────────
def build_release_all():
    if IS_WINDOWS:
        build_setup()
        build_portable_windows()
        build_onefile()
        clean_temp()
        return

    build_appimage()
    clean_temp()  # Linux build/SuyliosDownloader temizle ki Windows onedir ile çakışmasın
    build_setup()
    build_portable_windows()  # build_setup()'ın ürettiği Windows onedir önbelleğini paylaşır
    build_win_onefile()
    clean_temp()


def main():
    arg = sys.argv[1].lower() if len(sys.argv) > 1 else "all"
    if arg in ("1", "portable", "win-portable"):
        build_portable()
        clean_temp()
    elif arg == "linux-portable":
        build_portable_linux()
        clean_temp()
    elif arg in ("2", "setup", "installer"):
        build_setup()
        clean_temp()
    elif arg == "win-onefile":
        build_win_onefile()
        clean_temp()
    elif arg in ("3", "onefile", "appimage", "exe"):
        build_onefile()
        clean_temp()
    elif arg in ("4", "all", "release-all"):
        build_release_all()
    elif arg == "clean":
        clean_temp()
        shutil.rmtree(DIST_DIR, ignore_errors=True)
        print("[TAMAM] build/ ve dist/ temizlendi.")
    elif arg == "deps":
        req_file = PROJECT_ROOT / "requirements.txt"
        if req_file.is_file():
            subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "-r", str(req_file)], check=False)
    else:
        print("Kullanım: build.py [portable|win-portable|linux-portable|appimage|setup|onefile|win-onefile|release-all|all|clean|deps]")


if __name__ == "__main__":
    main()
