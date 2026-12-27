# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for ClipAtlas Studio v0.3.0 (Ultra-Slim Windows 11 --onedir GUI bundle).

Strictly uses --onedir (never --onefile) and disables UPX to avoid Windows
Defender false positives and keep cold startup instantaneous.

v0.3.0 Ultra-Slim Architecture (~185-205 MB dist/, ~60-75 MB LZMA2/ultra64 installer):
- CUDA cuBLAS (`cublas64_12.dll` + `cublasLt64_12.dll`, ~735 MB) is EXCLUDED by default
  (`CLIP_ATLAS_BUNDLE_CUDA=0`). Tiny `ctranslate2/cudnn64_9.dll` (0.25 MB) stays bundled so
  1-click on-demand GPU pack install into `%LOCALAPPDATA%\\ClipAtlasStudio\\cuda_runtime\\`
  (or host CUDA Toolkit / `.venv`) hot-enables RTX acceleration immediately.
  Pass `CLIP_ATLAS_BUNDLE_CUDA=1` (via `-WithCuda`) to build an offline CUDA-bundled build.
- Static `ffmpeg.exe` + `ffprobe.exe` (~201 MB) are EXCLUDED by default
  (`CLIP_ATLAS_BUNDLE_FFMPEG=0`). Live WASAPI needs neither; Tab 2 & media files use system
  PATH `ffmpeg`/`ffprobe`, `%LOCALAPPDATA%\\ClipAtlasStudio\\tools\\ffmpeg\\`, or stdlib `wave`.
  Pass `CLIP_ATLAS_BUNDLE_FFMPEG=1` (via `-BundleFfmpeg`) to embed static FFmpeg binaries.
- `av` / `av.libs` (-79.4 MB), `scipy` / `scipy.libs` / `pywt` (-37.6 MB), `hf_xet` (-9.7 MB),
  `yt_dlp` Python pkg (-5.1 MB PYZ; invoked via external binary), CLI-only `typer`/`rich`/
  `pygments`/`click`/`markdown_it` (-2.7 MB PYZ), `sqlite3` (-1.6 MB), unused `PIL` codecs
  (`_avif`/`_imagingft`/`_imagingcms`/`_imagingtk`/`_imagingmath`, -2.2 MB) and `onnxruntime`
  docs/datasets are cleanly excluded (keeping x64/x86/arm64 WebView2Loader.dll for pywebview
  runtime parity) with zero runtime bugs via `packaging/rthook_slim.py` +
  `backend.ensure_faster_whisper_av_guard()`.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import shutil
import sys
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

SPEC_DIR = Path(SPECPATH).resolve()
ROOT = SPEC_DIR.parent
APP_ENTRY = ROOT / "app_main.py"
UI_DIR = ROOT / "ui"
ASSETS_DIR = ROOT / "assets"
ICON_FILE = ASSETS_DIR / "clip_atlas_studio.ico"
RTHOOK_SLIM = SPEC_DIR / "rthook_slim.py"


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _parse_version(raw: str) -> tuple[str, tuple[int, int, int, int]]:
    cleaned = (raw or "0.3.0").strip()
    nums = [int(p) for p in re.findall(r"\d+", cleaned)[:4]]
    while len(nums) < 4:
        nums.append(0)
    dotted = ".".join(str(x) for x in nums[:3])
    return dotted, (nums[0], nums[1], nums[2], nums[3])


def _build_version_info(version_str: str, version_tuple: tuple[int, int, int, int]) -> VSVersionInfo:
    file_ver_str = ".".join(str(x) for x in version_tuple)
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=version_tuple,
            prodvers=version_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "ClipAtlas Studio"),
                            StringStruct(
                                "FileDescription",
                                "ClipAtlas Studio - Ultra-Slim Real-Time EN-to-ZH Subtitle & Interactive Book Desktop App",
                            ),
                            StringStruct("FileVersion", file_ver_str),
                            StringStruct("InternalName", "ClipAtlasStudio"),
                            StringStruct("OriginalFilename", "ClipAtlasStudio.exe"),
                            StringStruct("ProductName", "ClipAtlas Studio"),
                            StringStruct("ProductVersion", version_str),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ],
    )


def _resolve_tool(env_var: str, exe_name: str) -> str:
    candidate = os.environ.get(env_var, "").strip()
    if candidate and Path(candidate).is_file():
        return str(Path(candidate).resolve())
    found = shutil.which(exe_name)
    if found:
        return str(Path(found).resolve())
    raise FileNotFoundError(
        f"Required external binary '{exe_name}' not found for -BundleFfmpeg build. "
        f"Install it on PATH or set {env_var}."
    )


def _clip_atlas_templates_dir() -> Path:
    render_pkg = importlib.import_module("clip_atlas.render")
    if render_pkg.__file__ is None:
        raise RuntimeError("Could not locate clip_atlas.render package directory.")
    templates_dir = Path(render_pkg.__file__).resolve().parent / "templates"
    if not templates_dir.is_dir():
        raise FileNotFoundError(f"clip_atlas templates directory missing: {templates_dir}")
    return templates_dir


def _collect_cublas_binaries(bundle_cuda: bool) -> list[tuple[str, str]]:
    """Collect ONLY cublas64_12.dll + cublasLt64_12.dll when explicitly requested (-WithCuda)."""
    if not bundle_cuda:
        print(
            "[spec] CLIP_ATLAS_BUNDLE_CUDA=0 -> ultra-slim build (no 735 MB cuBLAS DLLs; "
            "keeping 0.25 MB cudnn64_9.dll for 1-click on-demand RTX GPU pack)."
        )
        return []

    required_names = ("cublas64_12.dll", "cublasLt64_12.dll")
    search_dirs: list[Path] = []

    try:
        spec = importlib.util.find_spec("nvidia.cublas")
        if spec and spec.submodule_search_locations:
            for loc in spec.submodule_search_locations:
                search_dirs.append(Path(loc) / "bin")
    except Exception:
        pass

    venv_bin = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin"
    if venv_bin not in search_dirs:
        search_dirs.append(venv_bin)

    found: dict[str, Path] = {}
    for folder in search_dirs:
        if not folder.is_dir():
            continue
        for dll_name in required_names:
            if dll_name not in found:
                candidate = folder / dll_name
                if candidate.is_file():
                    found[dll_name] = candidate.resolve()

    if len(found) == len(required_names):
        total_mb = sum(p.stat().st_size for p in found.values()) / (1024 * 1024)
        print(
            f"[spec] Bundling RTX/CUDA 12 cuBLAS DLLs into nvidia/cublas/bin "
            f"({', '.join(found.keys())}, {total_mb:.1f} MB raw)."
        )
        return [(str(found[name]), "nvidia/cublas/bin") for name in required_names]

    missing = [n for n in required_names if n not in found]
    raise FileNotFoundError(
        f"CLIP_ATLAS_BUNDLE_CUDA=1 requested but cuBLAS DLLs are missing: {missing}"
    )


def _safe_collect_data(pkg_name: str) -> list[tuple[str, str]]:
    try:
        return collect_data_files(pkg_name)
    except Exception:
        return []


def _safe_collect_bins(pkg_name: str) -> list[tuple[str, str]]:
    try:
        return collect_dynamic_libs(pkg_name)
    except Exception:
        return []


def _safe_collect_submodules(pkg_name: str) -> list[str]:
    try:
        return collect_submodules(pkg_name)
    except Exception:
        return []


if not APP_ENTRY.is_file():
    raise FileNotFoundError(f"Desktop entry script missing: {APP_ENTRY}")
if not UI_DIR.is_dir():
    raise FileNotFoundError(f"UI directory missing: {UI_DIR}")
if not RTHOOK_SLIM.is_file():
    raise FileNotFoundError(f"Slim runtime hook missing: {RTHOOK_SLIM}")

APP_VERSION, APP_VERSION_TUPLE = _parse_version(os.environ.get("CLIP_ATLAS_VERSION", "0.3.0"))
VERSION_INFO = _build_version_info(APP_VERSION, APP_VERSION_TUPLE)
BUNDLE_CUDA = _env_flag("CLIP_ATLAS_BUNDLE_CUDA", default=False)
BUNDLE_FFMPEG = _env_flag("CLIP_ATLAS_BUNDLE_FFMPEG", default=False)

templates_dir = _clip_atlas_templates_dir()

datas: list[tuple[str, str]] = [
    (str(UI_DIR), "ui"),
    (str(templates_dir), "clip_atlas/render/templates"),
]
if ASSETS_DIR.is_dir():
    datas.append((str(ASSETS_DIR), "assets"))

# Only collect truly required runtime data (silero_vad_v6.onnx, webview JS/x64 libs, pythonnet deps).
for pkg in (
    "faster_whisper",
    "webview",
    "pythonnet",
    "clr_loader",
):
    datas.extend(_safe_collect_data(pkg))

binaries: list[tuple[str, str]] = []
if BUNDLE_FFMPEG:
    ffmpeg_exe = _resolve_tool("CLIP_ATLAS_FFMPEG", "ffmpeg")
    ffprobe_exe = _resolve_tool("CLIP_ATLAS_FFPROBE", "ffprobe")
    print(f"[spec] CLIP_ATLAS_BUNDLE_FFMPEG=1 -> bundling static ffmpeg & ffprobe.")
    binaries.extend([(ffmpeg_exe, "."), (ffprobe_exe, ".")])
else:
    print(
        "[spec] CLIP_ATLAS_BUNDLE_FFMPEG=0 -> ultra-slim build (no 201 MB static ffmpeg/ffprobe; "
        "resolves system PATH, %LOCALAPPDATA%\\ClipAtlasStudio\\tools\\ffmpeg\\, or stdlib wave)."
    )

for pkg in (
    "ctranslate2",
    "onnxruntime",
    "webview",
    "clr_loader",
    "pythonnet",
):
    binaries.extend(_safe_collect_bins(pkg))

binaries.extend(_collect_cublas_binaries(BUNDLE_CUDA))

clip_atlas_submods = [
    m
    for m in _safe_collect_submodules("clip_atlas")
    if m != "clip_atlas.cli" and not m.startswith("clip_atlas.cli.")
]

hiddenimports: list[str] = [
    "webview",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "clr_loader",
    "pythonnet",
    "pyaudiowpatch",
    "faster_whisper",
    "faster_whisper.vad",
    "ctranslate2",
    "onnxruntime",
    "tokenizers",
    "huggingface_hub",
    "numpy",
    "clip_atlas",
    "clip_atlas.pipeline",
    "clip_atlas.schema",
    "clip_atlas.errors",
    "clip_atlas.fs_safety",
    "clip_atlas.toolpath",
    "clip_atlas.sources",
    "clip_atlas.sources.chapters",
    "clip_atlas.sources.local",
    "clip_atlas.sources.rss",
    "clip_atlas.sources.url_guard",
    "clip_atlas.sources.ytdlp",
    "clip_atlas.ingest",
    "clip_atlas.ingest.media",
    "clip_atlas.ingest.subtitles",
    "clip_atlas.ingest.tracks",
    "clip_atlas.analyze",
    "clip_atlas.analyze.budget",
    "clip_atlas.analyze.frame_ops",
    "clip_atlas.analyze.keyframes",
    "clip_atlas.analyze.segmenter",
    "clip_atlas.render",
    "clip_atlas.render.auditor",
    "clip_atlas.render.builder",
    "pysubs2",
    "charset_normalizer",
    "PIL",
    "PIL.Image",
    "PIL.ImageFilter",
    "PIL.WebPImagePlugin",
    "PIL.PngImagePlugin",
    "PIL.JpegImagePlugin",
    "imagehash",
    "pydantic",
    "pydantic_core",
    "jinja2",
    "truststore",
    "ssl",
    "feedparser",
    "wave",
]
hiddenimports.extend(_safe_collect_submodules("backend"))
hiddenimports.extend(clip_atlas_submods)
hiddenimports = sorted(set(hiddenimports))

excludes: list[str] = [
    # Dev / test / packaging tooling
    "pytest",
    "_pytest",
    "playwright",
    "mypy",
    "ruff",
    "setuptools",
    "pip",
    "wheel",
    "pydoc_data",
    "idlelib",
    "turtle",
    "turtledemo",
    "ensurepip",
    "venv",
    "lib2to3",
    # Unused GUI & heavy ML/data frameworks
    "tkinter",
    "_tkinter",
    "matplotlib",
    "pandas",
    "IPython",
    "jupyter",
    "torch",
    "tensorflow",
    "sklearn",
    "cv2",
    # v0.3.0 audited heavy exclusions (zero runtime impact via rthook_slim.py)
    "av",
    "scipy",
    "pywt",
    "hf_xet",
    "yt_dlp",
    # CLI-only packages (pulled by clip_atlas.cli / huggingface_hub.cli)
    "clip_atlas.cli",
    "typer",
    "rich",
    "pygments",
    "click",
    "markdown_it",
    "shellingham",
    # Zero-caller Pillow codecs (keeps PIL._imaging + PIL._webp + stdlib sqlite3 intact)
    "PIL.AvifImagePlugin",
    "PIL._avif",
    "PIL.ImageFont",
    "PIL._imagingft",
    "PIL.ImageCms",
    "PIL._imagingcms",
    "PIL.ImageTk",
    "PIL._imagingtk",
    "PIL.ImageMath",
    "PIL._imagingmath",
    # Unused onnxruntime & numpy subpackages
    "onnxruntime.quantization",
    "onnxruntime.transformers",
    "onnxruntime.tools",
    "onnxruntime.training",
    "numpy.testing",
    "numpy.f2py",
    "numpy.distutils",
    "numpy._core.tests",
    # Never auto-pull unused NVIDIA packages
    "nvidia.cuda_nvrtc",
    "nvidia.cudnn",
    "nvidia.cuda_runtime",
]
if not BUNDLE_CUDA:
    excludes.extend(["nvidia", "nvidia.cublas"])

a = Analysis(
    [str(APP_ENTRY)],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(RTHOOK_SLIM)],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# Deterministic post-analysis filter stripping any transitively dragged-in bloat.
_DROP_SUBSTRINGS = [
    "av.libs",
    "/av/",
    "\\av\\",
    "scipy.libs",
    "/scipy/",
    "\\scipy\\",
    "/pywt/",
    "\\pywt\\",
    "hf_xet",
    "pil/_avif",
    "pil\\_avif",
    "pil/_imagingft",
    "pil\\_imagingft",
    "pil/_imagingcms",
    "pil\\_imagingcms",
    "pil/_imagingtk",
    "pil\\_imagingtk",
    "pil/_imagingmath",
    "pil\\_imagingmath",
    "nvblas64_12.dll",
    "nvrtc",
    "onnxruntime/datasets",
    "onnxruntime\\datasets",
    "onnxruntime/tools",
    "onnxruntime\\tools",
    "thirdpartynotices.txt",
    "privacy.md",
]
if not BUNDLE_CUDA:
    _DROP_SUBSTRINGS.extend(["nvidia/cublas", "nvidia\\cublas", "cublas64_12.dll", "cublaslt64_12.dll"])


def _should_drop(entry: tuple[str, ...]) -> bool:
    dest = entry[0].lower().replace("\\", "/")
    src = entry[1].lower().replace("\\", "/") if len(entry) > 1 else ""
    if dest.endswith(".pdb") or dest.endswith(".pyi") or dest.endswith("/py.typed") or dest == "py.typed":
        return True
    for pat in _DROP_SUBSTRINGS:
        norm = pat.replace("\\", "/")
        if norm in dest or norm in src:
            return True
    return False


a.binaries = [entry for entry in a.binaries if not _should_drop(entry)]
a.datas = [entry for entry in a.datas if not _should_drop(entry)]

pyz = PYZ(a.pure)

exe_kwargs = {}
if ICON_FILE.is_file():
    exe_kwargs["icon"] = str(ICON_FILE)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ClipAtlasStudio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=VERSION_INFO,
    **exe_kwargs,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ClipAtlasStudio",
)
