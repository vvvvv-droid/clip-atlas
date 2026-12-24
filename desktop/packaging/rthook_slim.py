"""PyInstaller runtime hook for ultra-slim ClipAtlas Studio v0.3.0 builds.

Installs minimal, zero-overhead guards ONLY when heavy optional packages were
intentionally excluded from the frozen bundle:
1. `hf_xet` (-9.74 MB): sets `HF_HUB_DISABLE_XET=1` so `huggingface_hub` uses
   plain HTTP / `hf-mirror.com` with zero warnings.
2. `av` / PyAV (-79.43 MB): registers the same lightweight stub expected by
   `backend.is_av_available()` so `faster_whisper` imports cleanly while our
   pipeline feeds 16 kHz float32 `numpy.ndarray` audio directly.
3. `scipy` (-36.32 MB): registers an exact pure-NumPy Type-II DCT shim for
   `scipy.fftpack.dct` (matching SciPy to ~1e-13 and 0/50 phash mismatches) so
   `imagehash.phash()` inside `clip_atlas.analyze.keyframes` works identically
   without shipping 36 MB of SciPy + duplicate OpenBLAS.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from typing import Any


def _has_real_module(name: str) -> bool:
    if name in sys.modules:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def _configure_hf_xet() -> None:
    if not _has_real_module("hf_xet"):
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


def _install_av_stub() -> None:
    if _has_real_module("av"):
        return
    stub = types.ModuleType("av")
    stub._clip_atlas_av_shim = True
    stub.__doc__ = "Lightweight stub installed when PyAV is omitted in slim builds."

    def _missing_av_attr(attr: str) -> Any:
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        raise ImportError(
            "PyAV (av) is omitted in lightweight ClipAtlas Studio builds; "
            "pass numpy.ndarray directly or decode media via ffmpeg/wave."
        )

    stub.__getattr__ = _missing_av_attr  # type: ignore[method-assign]
    sys.modules["av"] = stub


def _install_scipy_fftpack_shim() -> None:
    if _has_real_module("scipy"):
        return

    scipy_pkg = types.ModuleType("scipy")
    scipy_pkg.__path__ = []  # mark as package for submodule imports
    scipy_pkg._clip_atlas_scipy_shim = True

    fftpack_mod = types.ModuleType("scipy.fftpack")
    fftpack_mod._clip_atlas_scipy_shim = True

    def _dct(
        x: Any,
        type: int = 2,
        n: int | None = None,
        axis: int = -1,
        norm: str | None = None,
        overwrite_x: bool = False,
    ) -> Any:
        """Exact pure-NumPy Type-II DCT matching `scipy.fftpack.dct` to ~1e-13."""
        del overwrite_x
        if type != 2:
            raise NotImplementedError(
                f"Slim scipy.fftpack.dct shim only implements Type-II DCT (got type={type})."
            )
        import numpy as np

        arr = np.asarray(x, dtype=np.float64)
        arr = np.moveaxis(arr, axis, -1)
        if n is not None:
            cur = arr.shape[-1]
            if n < cur:
                arr = arr[..., :n]
            elif n > cur:
                pad_widths = [(0, 0)] * arr.ndim
                pad_widths[-1] = (0, n - cur)
                arr = np.pad(arr, pad_widths)

        length = arr.shape[-1]
        if length == 0:
            return np.moveaxis(arr.copy(), -1, axis)

        idx = np.arange(length, dtype=np.float64)
        k = idx[:, None]
        basis = 2.0 * np.cos(np.pi * k * (2.0 * idx + 1.0) / (2.0 * length))
        out = arr @ basis.T

        if norm == "ortho":
            out[..., 0] /= np.sqrt(4.0 * length)
            if length > 1:
                out[..., 1:] /= np.sqrt(2.0 * length)
        elif norm is not None:
            raise ValueError(f"Unsupported DCT norm in slim shim: {norm!r}")

        return np.moveaxis(out, -1, axis)

    fftpack_mod.dct = _dct  # type: ignore[attr-defined]
    scipy_pkg.fftpack = fftpack_mod  # type: ignore[attr-defined]
    sys.modules["scipy"] = scipy_pkg
    sys.modules["scipy.fftpack"] = fftpack_mod


_configure_hf_xet()
_install_av_stub()
_install_scipy_fftpack_shim()
