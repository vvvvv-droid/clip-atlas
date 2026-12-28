"""Faster-Whisper English ASR engine with RTX 5060 CUDA 12 acceleration,
HuggingFace Mirror auto-fallback, strong Whisper hallucination filtering,
model cache inventory, and bulletproof CUDA -> CPU int8 fallback.
"""

from __future__ import annotations

import ctypes
import gc
import importlib.util
import logging
import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from backend import (
    default_data_dir,
    ensure_faster_whisper_av_guard,
    register_cuda_dll_directories,
)

logger = logging.getLogger(__name__)

# Silence noisy Windows symlink warnings from huggingface_hub.
if os.name == "nt":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# Disable HuggingFace Xet downloader gracefully when optional `hf_xet` (~9.7 MB) is excluded.
try:
    if importlib.util.find_spec("hf_xet") is None:
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
except (ImportError, ValueError, AttributeError):
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

# Register CUDA/cuBLAS DLL directories early (both .venv and frozen PyInstaller builds).
register_cuda_dll_directories()

HF_MIRROR_ENDPOINT = "https://hf-mirror.com"
VALID_HF_MIRROR_MODES = ("auto", "on", "off")

VALID_ASR_MODELS = (
    "tiny.en",
    "base.en",
    "small.en",
    "distil-medium.en",
    "large-v3-turbo",
    "medium.en",
    "tiny",
    "base",
    "small",
)
VALID_DEVICE_MODES = ("auto", "cuda", "cpu")
_SUBPROCESS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_MODEL_REPO_FALLBACK: dict[str, str] = {
    "tiny.en": "Systran/faster-whisper-tiny.en",
    "tiny": "Systran/faster-whisper-tiny",
    "base.en": "Systran/faster-whisper-base.en",
    "base": "Systran/faster-whisper-base",
    "small.en": "Systran/faster-whisper-small.en",
    "small": "Systran/faster-whisper-small",
    "medium.en": "Systran/faster-whisper-medium.en",
    "distil-medium.en": "Systran/faster-distil-whisper-medium.en",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}

RECOMMENDED_MODEL_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "tiny.en",
        "name": "tiny.en",
        "label": "Tiny English",
        "size_hint": "75 MB",
        "size_mb": 75,
        "speed_badge": "极速",
        "quality_badge": "基础",
        "description": "超轻量入门英文模型，低配 CPU 也能毫秒级响应",
        "languages": "en",
        "recommended": False,
        "min_vram_mb": 512,
    },
    {
        "id": "base.en",
        "name": "base.en",
        "label": "Base English",
        "size_hint": "145 MB",
        "size_mb": 145,
        "speed_badge": "极快",
        "quality_badge": "均衡",
        "description": "默认推荐，速度与准确度兼备（GPU 单句约 60-90ms）",
        "languages": "en",
        "recommended": True,
        "min_vram_mb": 1024,
    },
    {
        "id": "small.en",
        "name": "small.en",
        "label": "Small English",
        "size_hint": "480 MB",
        "size_mb": 480,
        "speed_badge": "很快",
        "quality_badge": "高精",
        "description": "课程讲座与科普视频高精度英文识别",
        "languages": "en",
        "recommended": True,
        "min_vram_mb": 1536,
    },
    {
        "id": "distil-medium.en",
        "name": "distil-medium.en",
        "label": "Distil Medium EN",
        "size_hint": "790 MB",
        "size_mb": 790,
        "speed_badge": "快 (GPU)",
        "quality_badge": "极高",
        "description": "蒸馏加速版中型英文模型，RTX GPU 强烈推荐",
        "languages": "en",
        "recommended": True,
        "min_vram_mb": 2048,
    },
    {
        "id": "large-v3-turbo",
        "name": "large-v3-turbo",
        "label": "Large V3 Turbo",
        "size_hint": "1.6 GB",
        "size_mb": 1600,
        "speed_badge": "GPU 旗舰",
        "quality_badge": "旗舰多语",
        "description": "复杂口音与专业术语最高精度（建议 6GB+ 显存 GPU）",
        "languages": "multi",
        "recommended": False,
        "min_vram_mb": 4096,
    },
)

# Always-reject boilerplate hallucinations regardless of BGM loudness.
_ALWAYS_REJECT_PHRASES = frozenset(
    {
        "thanks for watching.",
        "thanks for watching!",
        "thanks for watching",
        "thank you for watching.",
        "thank you for watching!",
        "thank you for watching",
        "thank you for listening.",
        "thanks for listening.",
        "please subscribe.",
        "please subscribe!",
        "subscribe.",
        "[blank_audio]",
        "(music)",
        "[music]",
        "(applause)",
        "[applause]",
        "(laughter)",
        "[laughter]",
        "...",
        "..",
        ".",
    }
)

# Soft hallucinations rejected when audio is quiet or no_speech_prob is elevated.
_SOFT_HALLUCINATION_PHRASES = frozenset(
    {
        "thank you.",
        "thank you",
        "thanks.",
        "thanks",
        "thank you so much.",
        "thank you very much.",
        "bye.",
        "bye",
        "bye-bye.",
        "i'll see you in the next video.",
        "i'll see you in the next video",
        "see you in the next video.",
        "see you in the next video",
        "see you next time.",
        "i'll see you next time.",
        "see you in the next one.",
    }
)

_SINGLE_WORD_NOISE = frozenset(
    {
        "you",
        "so",
        "yeah",
        "yes",
        "no",
        "uh",
        "um",
        "hmm",
        "hm",
        "oh",
        "ah",
        "hey",
        "bye",
        "okay",
        "ok",
        "the",
        "and",
        "a",
        "i",
        "it",
        "uh-huh",
    }
)

_HALLUCINATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:subtitles?|captions?|transcribed|translated)\s+(?:by|provided\s+by)\b.*",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:amara\.org|mbc\s+news|please\s+(?:like\s+and\s+)?subscribe|don'?t\s+forget\s+to\s+subscribe)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:(?:visit|see|at|for\s+more\s+(?:info|information)\s+visit)\s+)?"
        r"(?:www\.[a-z0-9.-]+\.[a-z]{2,}\S*|https?://\S+)[\s.!?]*$",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:\[[^\]]{1,32}\]|\([^)]{1,32}\))$"),
    re.compile(r"^[\s.,!?…\-–—♪🎵*#\[\]()]+$"),
)

_WORD_CLEAN_RE = re.compile(r"[^\w']+", re.UNICODE)


@dataclass(frozen=True)
class GPUInfo:
    """Detected CUDA/GPU hardware & runtime library availability."""

    gpu_available: bool
    gpu_name: str
    cuda_device_count: int
    cublas_available: bool
    vram_mb: int = 0

    @property
    def cuda_ready(self) -> bool:
        return self.gpu_available and self.cublas_available

    @property
    def cuda_status_text(self) -> str:
        if self.cuda_ready:
            return f"{_shorten_gpu_name(self.gpu_name)} · CUDA 加速就绪"
        if self.gpu_available:
            return (
                f"检测到 {_shorten_gpu_name(self.gpu_name)}（缺少 cuBLAS 12，将自动使用 CPU int8）"
            )
        return "CPU int8 本地推理"


@dataclass(frozen=True)
class ASRResult:
    """Single transcribed English utterance."""

    text: str
    language: str
    elapsed_ms: int
    device: str
    compute_type: str = ""


_GPU_INFO_CACHE: GPUInfo | None = None
_GPU_INFO_LOCK = threading.Lock()


def _shorten_gpu_name(gpu_name: str) -> str:
    cleaned = gpu_name.strip()
    if not cleaned:
        return "GPU"
    cleaned = re.sub(r"^NVIDIA\s+GeForce\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+Laptop\s+GPU$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip() or "GPU"


def _check_cublas_dll() -> bool:
    """Verify BOTH ``cublas64_12.dll`` and ``cublasLt64_12.dll`` load cleanly on Windows."""
    if os.name != "nt":
        return True
    register_cuda_dll_directories()
    for dll_name in ("cublas64_12.dll", "cublasLt64_12.dll"):
        try:
            ctypes.WinDLL(dll_name)
        except OSError:
            return False
    return True


def _query_nvidia_smi() -> tuple[str, int]:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            creationflags=_SUBPROCESS_NO_WINDOW,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if parts and parts[0]:
                    vram = 0
                    if len(parts) > 1:
                        try:
                            vram_val = float(parts[1])
                            if math.isfinite(vram_val) and vram_val > 0:
                                vram = int(vram_val)
                        except ValueError:
                            vram = 0
                    return parts[0], vram
    except Exception:
        pass
    return "", 0


def detect_gpu_info(*, force_refresh: bool = False) -> GPUInfo:
    """Detect NVIDIA GPU, VRAM, and CTranslate2 + cuBLAS 12 readiness (cached)."""
    global _GPU_INFO_CACHE
    with _GPU_INFO_LOCK:
        if _GPU_INFO_CACHE is not None and not force_refresh:
            return _GPU_INFO_CACHE

        register_cuda_dll_directories()
        cuda_count = 0
        try:
            import ctranslate2  # type: ignore[import-not-found]

            cuda_count = int(ctranslate2.get_cuda_device_count())
        except Exception:
            cuda_count = 0

        gpu_name, vram_mb = _query_nvidia_smi() if cuda_count > 0 else ("", 0)
        cublas_ok = _check_cublas_dll() if cuda_count > 0 else False
        info = GPUInfo(
            gpu_available=cuda_count > 0,
            gpu_name=gpu_name,
            cuda_device_count=cuda_count,
            cublas_available=cublas_ok,
            vram_mb=vram_mb,
        )
        _GPU_INFO_CACHE = info
        return info


def _resolve_model_repo_id(model_name: str) -> str:
    try:
        ensure_faster_whisper_av_guard()
        from faster_whisper import utils as fw_utils  # type: ignore[import-not-found]

        repo = getattr(fw_utils, "_MODELS", {}).get(model_name)
        if isinstance(repo, str) and repo:
            return repo
    except Exception:
        pass
    return _MODEL_REPO_FALLBACK.get(model_name, model_name)


def _find_cached_model_snapshot(model_name: str, cache_dir: Path | None = None) -> Path | None:
    """Locate a complete local CTranslate2 Whisper snapshot containing ``model.bin``."""
    direct = Path(model_name)
    if direct.is_dir() and (direct / "model.bin").is_file():
        return direct

    repo_id = _resolve_model_repo_id(model_name)
    folder_name = f"models--{repo_id.replace('/', '--')}"

    roots: list[Path] = []
    if cache_dir is not None:
        roots.append(Path(cache_dir))
    else:
        roots.append(default_data_dir() / "models")

    hf_hub_cache = os.environ.get("HF_HUB_CACHE", "").strip()
    if hf_hub_cache:
        roots.append(Path(hf_hub_cache))
    hf_home = os.environ.get("HF_HOME", "").strip()
    if hf_home:
        roots.append(Path(hf_home) / "hub")
    roots.append(Path.home() / ".cache" / "huggingface" / "hub")

    seen: set[Path] = set()
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        snapshots_dir = resolved / folder_name / "snapshots"
        if not snapshots_dir.is_dir():
            continue
        for snap in sorted(snapshots_dir.iterdir(), reverse=True):
            if snap.is_dir() and (snap / "model.bin").is_file():
                return snap
    return None


def _dir_size_mb(path: Path) -> float:
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                total += item.stat().st_size
    except OSError:
        pass
    return round(total / (1024 * 1024), 1)


def is_model_cached(model_name: str, cache_dir: Path | None = None) -> bool:
    """Return True if the requested Whisper CTranslate2 model is cached locally."""
    return _find_cached_model_snapshot(model_name, cache_dir=cache_dir) is not None


def list_available_models(cache_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return metadata & local cache status for all recommended Whisper models."""
    resolved_cache = cache_dir or (default_data_dir() / "models")
    gpu = detect_gpu_info()
    items: list[dict[str, Any]] = []
    for entry in RECOMMENDED_MODEL_CATALOG:
        snap = _find_cached_model_snapshot(entry["id"], cache_dir=resolved_cache)
        cached = snap is not None
        disk_mb = _dir_size_mb(snap) if snap is not None else 0.0
        min_vram = int(entry.get("min_vram_mb", 1024))
        vram_ok = (gpu.vram_mb >= min_vram) if (gpu.cuda_ready and gpu.vram_mb > 0) else True
        items.append(
            {
                "id": entry["id"],
                "name": entry["name"],
                "label": entry["label"],
                "size_hint": entry["size_hint"],
                "size_mb": entry["size_mb"],
                "speed_badge": entry["speed_badge"],
                "quality_badge": entry["quality_badge"],
                "description": entry["description"],
                "languages": entry["languages"],
                "recommended": entry["recommended"],
                "cached": cached,
                "downloaded": cached,
                "disk_mb": disk_mb,
                "vram_ok": vram_ok,
            }
        )
    return items


def build_whisper_prompt(
    prev_text: str | None,
    glossary_terms: list[str] | None = None,
    *,
    glossary: str | list[str] | None = None,
    max_glossary_chars: int = 120,
    max_total_chars: int = 240,
) -> str | None:
    """Build a budgeted Whisper ``initial_prompt`` combining domain glossary terms & trailing context."""
    raw_terms: list[str] = []
    if glossary_terms:
        raw_terms.extend(str(t) for t in glossary_terms)
    if glossary:
        if isinstance(glossary, str):
            for chunk in re.split(r"[\r\n;；]+", glossary):
                line = chunk.strip()
                if not line or line.startswith("#"):
                    continue
                src = re.split(r"\s*(?:=>|->|=|:|：)\s*", line, maxsplit=1)[0].strip()
                if src:
                    raw_terms.append(src)
        elif isinstance(glossary, list):
            for item in glossary:
                if isinstance(item, dict):
                    src = str(item.get("en") or item.get("src") or "").strip()
                    if src:
                        raw_terms.append(src)
                else:
                    raw_terms.append(str(item))

    parts: list[str] = []
    if raw_terms:
        picked: list[str] = []
        used = 0
        seen: set[str] = set()
        for raw in raw_terms:
            term = " ".join(str(raw).split()).strip()
            if not term:
                continue
            low = term.lower()
            if low in seen:
                continue
            cost = len(term) + (2 if picked else 0)
            if used + cost > max_glossary_chars:
                break
            seen.add(low)
            picked.append(term)
            used += cost
        if picked:
            parts.append("Terms: " + ", ".join(picked) + ".")

    prev_clean = " ".join((prev_text or "").split()).strip()
    if prev_clean:
        budget = max(40, max_total_chars - sum(len(p) + 1 for p in parts))
        parts.append(prev_clean[-budget:])

    combined = " ".join(parts).strip()
    return combined or None


def _has_repetition_hallucination(text: str) -> bool:
    """Detect Whisper decoder repetition loops (e.g. 'the the the the' or repeated clauses)."""
    raw_tokens = text.split()
    if len(raw_tokens) < 4:
        return False
    norm = [_WORD_CLEAN_RE.sub("", t).lower() for t in raw_tokens]
    norm = [w for w in norm if w]
    if len(norm) < 4:
        return False

    # 1) Same single token repeated 4+ times consecutively.
    run = 1
    for i in range(1, len(norm)):
        if norm[i] == norm[i - 1]:
            run += 1
            if run >= 4:
                return True
        else:
            run = 1

    # 2) Same 2..6-word phrase repeated 3+ times consecutively.
    n = len(norm)
    for k in range(2, min(7, n // 3 + 1)):
        for start in range(n - k * 3 + 1):
            phrase = norm[start : start + k]
            if (
                norm[start + k : start + 2 * k] == phrase
                and norm[start + 2 * k : start + 3 * k] == phrase
            ):
                return True
    return False


def filter_whisper_hallucination(
    text: str,
    *,
    rms: float,
    max_no_speech_prob: float = 0.0,
) -> str:
    """Clean Whisper output and reject boilerplate, silence, and repetition hallucinations."""
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return ""

    lowered = cleaned.lower()
    if lowered in _ALWAYS_REJECT_PHRASES:
        return ""
    if lowered in _SOFT_HALLUCINATION_PHRASES and (rms < 0.035 or max_no_speech_prob > 0.35):
        return ""

    for pat in _HALLUCINATION_PATTERNS:
        if pat.search(cleaned):
            return ""

    if _has_repetition_hallucination(cleaned):
        return ""

    words = [_WORD_CLEAN_RE.sub("", w).lower() for w in cleaned.split()]
    words = [w for w in words if w]
    if not words:
        return ""
    if (
        len(words) == 1
        and words[0] in _SINGLE_WORD_NOISE
        and (rms < 0.025 or max_no_speech_prob > 0.45)
    ):
        return ""
    if len(words) == 1 and len(words[0]) <= 1 and rms < 0.04:
        return ""

    return cleaned


class FasterWhisperASR:
    """Lazy-loading faster-whisper wrapper with RTX 5060 CUDA acceleration,
    HF Mirror auto-fallback, and rock-solid CUDA -> CPU int8 fallback.
    """

    def __init__(
        self,
        *,
        model_name: str = "base.en",
        device_mode: str = "auto",
        hf_mirror: str = "auto",
        cache_dir: Path | None = None,
        model_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._model_name = model_name if model_name in VALID_ASR_MODELS else "base.en"
        self._device_mode = device_mode if device_mode in VALID_DEVICE_MODES else "auto"
        self._hf_mirror = hf_mirror if hf_mirror in VALID_HF_MIRROR_MODES else "auto"
        self._cache_dir = cache_dir or (default_data_dir() / "models")
        self._model_factory = model_factory
        self._lock = threading.RLock()
        self._model: Any | None = None
        self._loaded_signature: tuple[str, str] | None = None
        self._active_device: str = "idle"
        self._active_compute_type: str = ""
        self._active_device_label: str = "未加载"
        self._fallback_reason: str = ""
        self._last_asr_ms: int = 0

    @property
    def uses_real_model(self) -> bool:
        return self._model_factory is None

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def active_device(self) -> str:
        return self._active_device

    @property
    def active_compute_type(self) -> str:
        return self._active_compute_type

    @property
    def active_device_label(self) -> str:
        return self._active_device_label

    @property
    def fallback_reason(self) -> str:
        return self._fallback_reason

    @property
    def last_asr_ms(self) -> int:
        return self._last_asr_ms

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def model_name(self) -> str:
        with self._lock:
            return self._model_name

    @property
    def device_mode(self) -> str:
        with self._lock:
            return self._device_mode

    @property
    def hf_mirror(self) -> str:
        with self._lock:
            return self._hf_mirror

    def configure(
        self,
        *,
        model_name: str | None = None,
        device_mode: str | None = None,
        hf_mirror: str | None = None,
    ) -> None:
        """Update target model/device/mirror; unloads current model if model/device changed."""
        with self._lock:
            new_model = (
                model_name if model_name and model_name in VALID_ASR_MODELS else self._model_name
            )
            new_device = (
                device_mode
                if device_mode and device_mode in VALID_DEVICE_MODES
                else self._device_mode
            )
            if hf_mirror and hf_mirror in VALID_HF_MIRROR_MODES:
                self._hf_mirror = hf_mirror
            if (new_model, new_device) != (self._model_name, self._device_mode):
                self._model_name = new_model
                self._device_mode = new_device
                self._model = None
                self._loaded_signature = None

    def unload(self) -> bool:
        """Release CTranslate2 WhisperModel weights/VRAM and run GC to reclaim memory."""
        with self._lock:
            if self._model is None:
                self._active_device = "idle"
                self._active_compute_type = ""
                self._active_device_label = "未加载"
                return False
            model_ref = self._model
            self._model = None
            self._loaded_signature = None
            self._active_device = "idle"
            self._active_compute_type = ""
            self._active_device_label = "未加载"
        inner = getattr(model_ref, "model", None)
        if inner is not None and hasattr(inner, "unload_model"):
            try:
                inner.unload_model(to_cpu=False)
            except Exception as exc:
                logger.debug("CTranslate2 unload_model failed cleanly: %s", exc)
        del inner, model_ref
        gc.collect()
        return True

    def _get_factory(self) -> Callable[..., Any]:
        if self._model_factory is not None:
            return self._model_factory
        register_cuda_dll_directories()
        ensure_faster_whisper_av_guard()
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        return WhisperModel

    def _model_size_hint(self, model_name: str) -> str:
        for item in RECOMMENDED_MODEL_CATALOG:
            if item["id"] == model_name:
                return str(item["size_hint"])
        return ""

    def download_model_files(
        self,
        model_name: str,
        *,
        on_stage: Callable[[str, str], None] | None = None,
    ) -> str:
        """Ensure model files are cached locally with HuggingFace Mirror auto-fallback."""
        if self._model_factory is not None:
            return model_name

        existing = _find_cached_model_snapshot(model_name, cache_dir=self._cache_dir)
        if existing is not None:
            return str(existing)

        repo_id = _resolve_model_repo_id(model_name)
        size_hint = self._model_size_hint(model_name)
        hint_suffix = f"（约 {size_hint}）" if size_hint else ""
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        allow_patterns = [
            "config.json",
            "preprocessor_config.json",
            "model.bin",
            "tokenizer.json",
            "vocabulary.*",
        ]

        try:
            from huggingface_hub import snapshot_download  # type: ignore[import-not-found]
        except Exception:
            if on_stage is not None:
                on_stage("downloading_model", f"正在下载语音模型 {model_name}{hint_suffix}...")
            return model_name

        mirror_mode = self._hf_mirror
        attempts: list[tuple[str | None, str]] = []
        if mirror_mode == "on":
            attempts.append(
                (
                    HF_MIRROR_ENDPOINT,
                    f"正在通过国内镜像下载语音模型 {model_name}{hint_suffix}...",
                )
            )
        elif mirror_mode == "off":
            attempts.append((None, f"正在下载语音模型 {model_name}{hint_suffix}..."))
        else:  # auto
            attempts.append((None, f"正在下载语音模型 {model_name}{hint_suffix}..."))
            attempts.append(
                (
                    HF_MIRROR_ENDPOINT,
                    f"HuggingFace 直连受限，自动切换国内镜像 (hf-mirror.com) 下载 {model_name}{hint_suffix}...",
                )
            )

        last_exc: Exception | None = None
        for endpoint, msg in attempts:
            if on_stage is not None:
                on_stage("downloading_model", msg)
            try:
                dl_kwargs: dict[str, Any] = {
                    "repo_id": repo_id,
                    "cache_dir": str(self._cache_dir),
                    "allow_patterns": allow_patterns,
                }
                if endpoint is not None:
                    dl_kwargs["endpoint"] = endpoint
                local_dir = snapshot_download(**dl_kwargs)
                return str(local_dir)
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Model download failed for %s (endpoint=%s): %s",
                    model_name,
                    endpoint or "default",
                    exc,
                )

        raise RuntimeError(f"语音模型 {model_name} 下载失败：{last_exc}")

    def _instantiate_and_warmup(
        self,
        factory: Callable[..., Any],
        model_ref: str,
        device: str,
        compute_type: str,
    ) -> Any:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {
            "device": device,
            "compute_type": compute_type,
            "download_root": str(self._cache_dir),
        }
        if self._model_factory is None and Path(model_ref).is_dir():
            kwargs["local_files_only"] = True
        if device == "cpu":
            cpu_count = os.cpu_count() or 4
            kwargs["cpu_threads"] = max(2, min(8, cpu_count // 2 or 2))

        model = factory(model_ref, **kwargs)

        # Warmup inference verifies cuBLAS/cuDNN/sm_120 kernels immediately on load!
        warmup = np.zeros(3200, dtype=np.float32)
        segments, _info = model.transcribe(
            warmup,
            language="en",
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        for _ in segments:
            pass
        return model

    def _format_device_label(self, device: str, compute_type: str, gpu_name: str) -> str:
        if device == "cuda":
            short = _shorten_gpu_name(gpu_name)
            return f"{short} · CUDA {compute_type}"
        return f"CPU {compute_type or 'int8'}"

    def ensure_loaded(
        self,
        on_status: Callable[[str], None] | None = None,
        on_stage: Callable[[str, str], None] | None = None,
    ) -> str:
        """Ensure the Whisper model is downloaded & loaded; return active device ('cuda'|'cpu')."""

        def _notify(stage: str, msg: str) -> None:
            if on_stage is not None:
                on_stage(stage, msg)
            elif on_status is not None:
                on_status(msg)

        with self._lock:
            sig = (self._model_name, self._device_mode)
            if self._model is not None and self._loaded_signature == sig:
                return self._active_device

            model_name = self._model_name
            device_mode = self._device_mode
            factory = self._get_factory()
            gpu_info = detect_gpu_info()
            self._fallback_reason = ""

            model_ref = self.download_model_files(model_name, on_stage=_notify)

            want_cuda = device_mode in ("auto", "cuda") and gpu_info.gpu_available
            if want_cuda and not gpu_info.cublas_available and self._model_factory is None:
                logger.info(
                    "CUDA device detected (%s) but cublas64_12/cublasLt64_12 unavailable; "
                    "falling back cleanly to CPU int8.",
                    gpu_info.gpu_name or "GPU",
                )
                self._fallback_reason = "未检测到 cuBLAS 12 运行库，已自动回退至 CPU int8 加速"
                want_cuda = False

            if want_cuda:
                gpu_short = _shorten_gpu_name(gpu_info.gpu_name)
                _notify("loading_model", f"正在加载语音模型 {model_name} ({gpu_short} GPU CUDA)...")
                cuda_exc: Exception | None = None
                for ctype in ("float16", "int8_float16"):
                    try:
                        self._model = self._instantiate_and_warmup(
                            factory, model_ref, "cuda", ctype
                        )
                        self._loaded_signature = sig
                        self._active_device = "cuda"
                        self._active_compute_type = ctype
                        self._active_device_label = self._format_device_label(
                            "cuda", ctype, gpu_info.gpu_name
                        )
                        return "cuda"
                    except Exception as exc:
                        cuda_exc = exc
                        err_lower = str(exc).lower()
                        if (
                            ctype == "float16"
                            and any(
                                k in err_lower for k in ("float16", "compute type", "unsupported")
                            )
                            and not any(
                                k in err_lower for k in ("cublas", "cudnn", "dll", "driver")
                            )
                        ):
                            logger.warning("CUDA float16 rejected, retrying int8_float16: %s", exc)
                            continue
                        break

                logger.warning(
                    "CUDA Whisper load/warmup failed; falling back to CPU int8: %s", cuda_exc
                )
                self._fallback_reason = f"GPU 加速初始化失败，已自动回退至 CPU int8 ({cuda_exc})"

            _notify("loading_model", f"正在加载语音模型 {model_name} (CPU int8)...")
            self._model = self._instantiate_and_warmup(factory, model_ref, "cpu", "int8")
            self._loaded_signature = sig
            self._active_device = "cpu"
            self._active_compute_type = "int8"
            self._active_device_label = self._format_device_label("cpu", "int8", "")
            return "cpu"

    def _run_transcribe_once(
        self,
        model: Any,
        audio_16k: np.ndarray,
        initial_prompt: str | None,
        *,
        use_inner_vad: bool = True,
        device: str = "cpu",
    ) -> tuple[list[str], float]:
        kwargs: dict[str, Any] = {
            "language": "en",
            "beam_size": 2 if device == "cuda" else 1,
            "vad_filter": bool(use_inner_vad),
            "condition_on_previous_text": False,
            "without_timestamps": True,
            "repetition_penalty": 1.08,
            "no_repeat_ngram_size": 3,
        }
        if initial_prompt:
            kwargs["initial_prompt"] = initial_prompt[-240:]

        try:
            segments, _info = model.transcribe(audio_16k, **kwargs)
            seg_list = list(segments)
        except Exception as exc:
            if "vad" in str(exc).lower() or "onnx" in str(exc).lower():
                kwargs["vad_filter"] = False
                segments, _info = model.transcribe(audio_16k, **kwargs)
                seg_list = list(segments)
            else:
                raise

        texts: list[str] = []
        max_no_speech = 0.0
        for seg in seg_list:
            no_speech = getattr(seg, "no_speech_prob", 0.0)
            avg_logprob = getattr(seg, "avg_logprob", 0.0)
            compression_ratio = getattr(seg, "compression_ratio", 1.0)
            if isinstance(no_speech, (int, float)):
                max_no_speech = max(max_no_speech, float(no_speech))
                if no_speech > 0.72:
                    continue
                if (
                    isinstance(avg_logprob, (int, float))
                    and no_speech > 0.55
                    and avg_logprob < -0.9
                ):
                    continue
            if isinstance(avg_logprob, (int, float)) and avg_logprob < -1.25:
                continue
            if isinstance(compression_ratio, (int, float)) and compression_ratio > 2.4:
                continue
            piece = str(getattr(seg, "text", "")).strip()
            if piece:
                texts.append(piece)
        return texts, max_no_speech

    def transcribe(
        self,
        audio_16k: np.ndarray,
        *,
        initial_prompt: str | None = None,
        use_inner_vad: bool = True,
        on_status: Callable[[str], None] | None = None,
        on_stage: Callable[[str, str], None] | None = None,
    ) -> ASRResult:
        """Transcribe a 16 kHz mono float32 chunk to English text."""
        started = time.monotonic()
        arr = np.asarray(audio_16k, dtype=np.float32)
        if arr.size < 1600:  # < 100 ms
            return ASRResult(
                text="",
                language="en",
                elapsed_ms=0,
                device=self.active_device,
                compute_type=self.active_compute_type,
            )

        rms = float(np.sqrt(float(np.mean(arr * arr)) + 1e-12))
        if not math.isfinite(rms) or rms < 0.002:
            return ASRResult(
                text="",
                language="en",
                elapsed_ms=0,
                device=self.active_device,
                compute_type=self.active_compute_type,
            )

        device = self.ensure_loaded(on_status=on_status, on_stage=on_stage)

        with self._lock:
            model = self._model
            model_name = self._model_name
            sig = self._loaded_signature
            compute_type = self._active_compute_type

        if model is None:
            return ASRResult(
                text="", language="en", elapsed_ms=0, device=device, compute_type=compute_type
            )

        try:
            texts, max_no_speech = self._run_transcribe_once(
                model, arr, initial_prompt, use_inner_vad=use_inner_vad, device=device
            )
        except Exception as exc:
            if device == "cuda":
                logger.warning("Runtime CUDA transcribe failed; switching to CPU int8: %s", exc)
                old_model_ref: Any | None = None
                with self._lock:
                    if self._model is not model or self._loaded_signature != sig:
                        return ASRResult(
                            text="",
                            language="en",
                            elapsed_ms=0,
                            device=self._active_device,
                            compute_type=self._active_compute_type,
                        )
                    old_model_ref = self._model
                    self._model = None
                    self._loaded_signature = None

                inner = getattr(old_model_ref, "model", None)
                if inner is not None and hasattr(inner, "unload_model"):
                    try:
                        inner.unload_model(to_cpu=False)
                    except Exception:
                        pass
                del inner, old_model_ref, model
                gc.collect()

                factory = self._get_factory()
                model_ref = (
                    str(_find_cached_model_snapshot(model_name, self._cache_dir) or model_name)
                    if self._model_factory is None
                    else model_name
                )
                cpu_model = self._instantiate_and_warmup(factory, model_ref, "cpu", "int8")
                with self._lock:
                    if (self._model_name, self._device_mode) != sig:
                        return ASRResult(
                            text="",
                            language="en",
                            elapsed_ms=0,
                            device=self._active_device,
                            compute_type=self._active_compute_type,
                        )
                    self._model = cpu_model
                    self._active_device = "cpu"
                    self._active_compute_type = "int8"
                    self._active_device_label = "CPU int8"
                    self._loaded_signature = sig
                    self._fallback_reason = f"CUDA 运行时异常，已自动切换至 CPU int8 ({exc})"
                    model = cpu_model
                    device = "cpu"
                    compute_type = "int8"
                texts, max_no_speech = self._run_transcribe_once(
                    model, arr, initial_prompt, use_inner_vad=use_inner_vad, device="cpu"
                )
            else:
                raise

        joined = filter_whisper_hallucination(
            " ".join(texts), rms=rms, max_no_speech_prob=max_no_speech
        )
        elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        self._last_asr_ms = elapsed_ms
        return ASRResult(
            text=joined,
            language="en",
            elapsed_ms=elapsed_ms,
            device=device,
            compute_type=compute_type,
        )


__all__ = [
    "HF_MIRROR_ENDPOINT",
    "RECOMMENDED_MODEL_CATALOG",
    "VALID_ASR_MODELS",
    "VALID_DEVICE_MODES",
    "VALID_HF_MIRROR_MODES",
    "ASRResult",
    "FasterWhisperASR",
    "GPUInfo",
    "build_whisper_prompt",
    "detect_gpu_info",
    "filter_whisper_hallucination",
    "is_model_cached",
    "list_available_models",
]
