# ClipAtlas Studio — Hostile Principal Audit & 100x Real-World Upgrade Plan

> **Auditor**: `audit-architect` (`gemini-4-neon-xhigh`)  
> **Target Repo**: `E:\chanwu\03_视频与多媒体工具\clip-atlas-desktop` (read-only ref: `E:\chanwu\03_视频与多媒体工具\clip-atlas`, git clean verified)  
> **Host Environment (Empirically Probed)**: Windows 11 Build `26300` · Python `3.12.16` · **NVIDIA GeForce RTX 5060 Laptop GPU** (`8151 MiB`, Blackwell `sm_120`, Driver `581.94`) · `ctranslate2 4.9.4` · `faster-whisper 1.2.1` · `pywebview 6.2.1` · `PyAudioWPatch 0.2.12.9` · TUN Fake-IP proxy (`198.18.0.x`)  
> **Real-World Benchmark Clip**: `E:\chanwu\03_视频与多媒体工具\clip-atlas-demo\3b1b_llm_briefly.mp4` (`478.0s`, `29.26 MB`, 720p H.264 + 44.1 kHz stereo AAC, `117` cues / `1305` words = **`163.8 WPM`**, median cue `3.55s`, median inter-cue gap **`0 ms`**)

---

## 0. Executive Verdict (Brutally Honest)

The current `v0.1.0` prototype passes mocked tests and looks clean in static screenshots, **but breaks down badly under real continuous English video playback on Windows 11**. Empirical probing uncovered **8 real P0 defects** that all mocked tests missed:

| # | Severity | Real-World Failure (Empirically Verified) | Root Cause (`file:line`) | 100x Impact Target |
|---|:---:|---|---|---|
| 1 | **P0** | **75% of real speech chopped mid-word** (`18/24` finals in 60s of 3B1B hit forced 3.0s ceiling!) + repeated overlap words at every boundary | `audio_capture.py:130-319` RMS-only VAD defeated by 3B1B soft BGM (`p5=0.0051, p25=0.032`); `live_pipeline.py:556` only checks `en == prev_interim` (NOT real LocalAgreement!) and has zero overlap word dedup | Silero VAD + true LocalAgreement-2 + clause-boundary flush + n-gram overlap dedup |
| 2 | **P0** | **Serial ASR + blocking cold TLS translation stalls live stream** (`~643 ms` cold urllib avg + observed **8.0 s TCP connect timeout** over TUN Fake-IP `198.18.0.13`!) | `live_pipeline.py:546-589` runs Whisper + `urllib.request.urlopen` on 1 single thread; `translator.py:59-63` opens new TLS socket per sentence; both free fallbacks are Google-only | Decoupled 2-stage Async ASR → Translate pipeline + Keep-Alive HTTPS pool (**`252 ms`** steady-state, **2.6x faster**) + multi-vendor fallback (`clients5` → `gtx` → `mymemory`) + circuit breaker |
| 3 | **P0** | **RTX 5060 Blackwell (`sm_120`) silently falls back to CPU `int8`** AND UI lies by displaying `RTX 5060 Laptop GPU` badge | `ctranslate2 4.9.4` ALREADY contains native `sm_120` kernels + `cudnn64_9.dll`; ONLY `cublas64_12.dll` + `cublasLt64_12.dll` (`nvidia-cublas-cu12>=12.8`) are missing! Plus `asr_engine.py:69-77` never registers `os.add_dll_directory()` for `nvidia/cublas/bin` and returns `True` if only 1 of 2 DLLs loads | Install `nvidia-cublas-cu12==12.9.2.10` (CUDA 12.9 Blackwell) + deterministic DLL loader + truthful runtime GPU/CPU badge + ~40–100 ms GPU ASR |
| 4 | **P0** | **Overlay spawns OFF-SCREEN on HiDPI Win11 laptops** (`125%/150%/200%` scale) | `app_main.py:93-104,166-171` uses `GetSystemMetrics(0/1)` (physical px once DPI-aware), then `pywebview 6.2.1` (`winforms.py:211-213`) multiplies `initial_x/y` by `self._scale` AGAIN! | Use logical `webview.screens[0]` + taskbar-safe `WorkingArea` + persisted geometry clamped to monitor bounds |
| 5 | **P0** | **Overlay steals focus from fullscreen video players & pollutes Alt-Tab / Taskbar; zero click-through lock** | `app_main.py:173-189` omits `focus=False, shadow=False`, `WS_EX_NOACTIVATE \| WS_EX_TOOLWINDOW`, `SW_SHOWNOACTIVATE`, and misses `edgechromium.py:290` calling `form.Activate()` on transparent windows! | True Win32 `WS_EX_NOACTIVATE \| WS_EX_TOOLWINDOW` + `WS_EX_LAYERED \| WS_EX_TRANSPARENT` click-through lock + Win32 `RegisterHotKey` global shortcuts + DWM borderless cleanup |
| 6 | **P0** | **Poor technical EN→ZH terminology + zero live feedback** (`"token"` → `"标记"`, `"attention"` → `"注意力"`, zero audio level meter, zero cue search/star/edit/SRT/MD) | `translator.py` has no glossary injection; `live_pipeline.py` emits no RMS level events; `index.html` lacks equalizer, search, star, edit, SRT/MD export, presets, model manager | Built-in editable Glossary + 15Hz SSE `audio_level` equalizer + Cue search/star/inline-edit + SRT/MD/VTT/Atlas exports + Provider presets & Test Connection + Local Model Manager |
| 7 | **P1** | **Screenshot-confirmed visual regressions** (`02`, `03`, `04`, `06`, `07`) | Snackbar at `bottom: 24px, z-index: 80` collides over `.stream-footer` AND punches through Settings Drawer scrim; clipped orphaned EN line at top of feed; overlay resting text vertically off-center; single-cue flash deletes fast 164 WPM speech before reading finishes | Reposition snackbar, add top scroll mask, optical vertical centering + optional 2-line rolling overlay history (0px hover overlap!), custom multi-res `.ico` |
| 8 | **P1** | **570 MB `dist/` bloat + 771 MB raw cuBLAS trade-off + weak smoke check & no install/uninstall test** | `dist/_internal` ships unused `scipy` subpackages (`optimize/_highspy`, `sparse`, etc. = 68.7 MB total scipy; ONLY `scipy.fftpack` is needed by `clip-atlas`/`imagehash`!) + `PIL._avif` (7.8 MB); `installer.iss` has no icon, no WebView2 check, no single-instance mutex, no clean uninstall prompt; `tests/` has zero real non-mock speech test | Prune unused `scipy.*` + `PIL._avif`, clean CUDA DLL bundling toggle (`CLIP_ATLAS_BUNDLE_CUDA`), `0.2.0` icon + metadata + WebView2 check + Mutex, real 3B1B ASR→ZH→Atlas test + silent Inno Setup install/uninstall test |

---

## 1. Empirical Hardware, GPU, Network & Audio Probe Results

### 1.1 RTX 5060 Blackwell (`sm_120`) GPU Forensics
- **Detected Hardware**: `NVIDIA GeForce RTX 5060 Laptop GPU`, `8151 MiB VRAM`, `Compute Capability 12.0` (`sm_120`), NVIDIA Driver `581.94`, `C:\Windows\System32\nvcuda.dll` loaded cleanly.
- **`ctranslate2 4.9.4` Binary Analysis**:
  - `ctranslate2.get_cuda_device_count() == 1`
  - `ctranslate2.get_supported_compute_types('cuda')` = `{'float16', 'int8_float16', 'bfloat16', 'int8_bfloat16', 'int8_float32', 'int8', 'float32'}`
  - **Native Blackwell kernels ALREADY compiled into `ctranslate2.dll`**: regex scan of fatbin tags confirms **`['sm_86', 'sm_100', 'sm_120']`**!
  - **Bundled DLLs in `.venv\Lib\site-packages\ctranslate2\`**: `ctranslate2.dll` (66.38 MB), **`cudnn64_9.dll`** (ALREADY present & loads cleanly!), `libiomp5md.dll`.
  - **PE referenced CUDA DLLs in `ctranslate2.dll`**: ONLY `cublas64_12.dll` + `nvcuda.dll` (and `cublas64_12.dll` transitively depends on `cublasLt64_12.dll`).
- **PyPI Wheel & Size Forensics (via HTTP Range ZIP Central Directory inspection)**:
  - `nvidia-cublas-cu12==12.9.3.13` has **NO `win_amd64` wheel** on PyPI (`[]`)!
  - **Latest `win_amd64` Blackwell-compatible wheel (`CUDA >= 12.8`, mandatory for `sm_120`)**:
    - **`nvidia-cublas-cu12==12.9.2.10`** (`nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl`, `553.16 MB` compressed):
      - `nvidia/cublas/bin/cublas64_12.dll`: `78.84 MB` compressed / **`102.52 MB`** raw
      - `nvidia/cublas/bin/cublasLt64_12.dll`: `474.13 MB` compressed / **`668.67 MB`** raw
      - `nvidia/cublas/bin/nvblas64_12.dll`: `0.13 MB` compressed / `0.33 MB` raw (not needed by CT2)
    - **CRITICAL**: Do NOT install `nvidia-cublas-cu12<=12.6` (predates Blackwell `sm_120`!) and do NOT install `nvidia-cudnn-cu12` (`698.32 MB` — completely unnecessary because `ctranslate2 4.9.4` already ships `cudnn64_9.dll`!).
  - **Recommended Exact GPU Strategy**:
    1. **`engine-100x`**: Install `nvidia-cublas-cu12==12.9.2.10` in `.venv` (`uv pip install nvidia-cublas-cu12==12.9.2.10` or `pip install`). Register DLL search paths in `backend/asr_engine.py` BEFORE importing/loading `ctranslate2` via `os.add_dll_directory()` + `os.environ["PATH"]` across:
       - `<exe_dir>/_internal/nvidia/cublas/bin`, `<exe_dir>/_internal`, `<exe_dir>`
       - `%LOCALAPPDATA%\ClipAtlasStudio\cuda_runtime` (allows users on lean builds to drop in / download CUDA DLLs without reinstalling!)
       - `<site-packages>/nvidia/cublas/bin`
       - `%CUDA_PATH%\bin` and `C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.*\bin` (sorted newest first, preferring `v12.8`/`v12.9`)
    2. **Verify BOTH `cublas64_12.dll` AND `cublasLt64_12.dll`** load cleanly, then run warmup inference on RTX 5060 (`compute_type="float16"`, fallback `"int8_float16"`, final fallback `"cpu"` / `"int8"`).
    3. **`packager-qa` Bundling Trade-off**: Bundling `cublas64_12.dll` + `cublasLt64_12.dll` adds **~771 MB uncompressed (~450–520 MB LZMA2 in installer)**, bringing the installer from ~160 MB to ~600+ MB. Support `CLIP_ATLAS_BUNDLE_CUDA=1` (or `-BundleCuda` in `build_win11.ps1`, default `on` ONLY if verified & acceptable to build time, OR default lean + explicit `-BundleCuda` switch — check size/time budget; **note**: Inno Setup 6 handles ~650 MB LZMA2 easily in ~90–150s, and if the target user is on RTX 5060 without CUDA Toolkit installed, bundling `cublas64_12.dll` + `cublasLt64_12.dll` makes the installed `.exe` genuinely GPU-accelerated out of the box!).

### 1.2 Live Win11 TUN Fake-IP Network Benchmarks
- **System proxy**: `urllib.request.getproxies() == {}`; TUN adapter maps all external domains to IPv4 Fake-IPs (`198.18.0.x`, `AF_INET` only, DNS `0–12 ms`).
- **5-Phrase Live Translation Latency Benchmark**:
  - **Current code (`urllib.request.urlopen` cold TLS every call, `translate.googleapis.com`)**:
    - First run: **FAILED WITH `TimeoutError: timed out` on `sock.connect()` after 8000 ms!**
    - Second run: `659, 619, 645, 626, 665 ms` (**mean `643 ms`**, paying full TCP+TLS handshake over TUN proxy on every single subtitle!).
  - **Keep-Alive `http.client.HTTPSConnection` (reused TLS socket)**:
    - `clients5.google.com/translate_a/t?client=dict-chrome-ex`: `638 ms` (first TLS), then **`252, 251, 270, 258 ms`** (**`258 ms` steady-state, 2.5x faster, 4x smaller JSON payload `49–67 B`!**).
    - `translate.googleapis.com/translate_a/single?client=gtx`: `797 ms` (first TLS), then **`255, 248, 255 ms`** (**`253 ms` steady-state**).
    - `api.mymemory.translated.net/get?langpair=en|zh-CN`: `ok 5/5`, steady-state **`792–913 ms`** (independent non-Google free fallback; also translated `"attention"` as `"注意力机制"`!).
  - **Dead endpoint warning**: `https://edge.microsoft.com/translate/auth` returned **HTTP `404`** — DO NOT use it!
  - **Model Hubs**: Both `huggingface.co` (`744 ms`) and `hf-mirror.com` (`1486 ms`) return HTTP `200`. Expose a Settings toggle **"使用国内加速镜像 (hf-mirror.com)"** that sets `HF_ENDPOINT=https://hf-mirror.com` for users without TUN proxy!

### 1.3 Real 3Blue1Brown Audio & WASAPI Host Audit
- **WASAPI Devices on Host**: 7 devices enumerated cleanly (`wasapi_ok=True`): 5 loopback devices (default: `wasapi-loopback-26` `耳机 (HyperX Cloud III) [Loopback]`, plus Senary Speakers, NVIDIA HDMI, FxSound, Senary Headphones — **ALL 48000 Hz, 2 ch**!) + 2 mics.
- **3B1B Real Speech Cadence (`3b1b_llm_briefly.mp4`)**:
  - Speaking rate: **`163.8 WPM`**, median cue `3.55s`, **median gap between cues = `0 ms`** (`p90 = 920 ms`), continuous subtle background music (`100ms` frame RMS percentiles `[p5..p99] = [0.0051, 0.0085, 0.032, 0.0796, 0.1232, 0.1605, 0.2223]`).
  - **Current `AdaptiveVADChunker(max_chunk_s=3.0)` on first 60s of 3B1B**:
    - Produced **`24` finals (`18` FORCED 3.0s splits = `75%`, only `6` natural pauses)** + **`40` interims** = **`64` Whisper+HTTP calls/minute**!
    - Boundaries: `0->3000`, `2700->5700`, `5400->8400`, `8100->11100` — mechanical 3s guillotine chops right through words and sentences!

---

## 2. Single Source of Truth: Cross-Agent Interface Contract

To ensure `@engine-100x`, `@ui-100x`, and `@packager-qa` integrate cleanly on the first merge with **zero broken endpoints or mismatched fields**, ALL three agents MUST adhere strictly to this contract (100% backward-compatible with existing `v0.1.0` fields!):

### 2.1 Backend REST API Endpoints (`backend/server.py`)
Keep all existing endpoints intact, and add/extend:

| Method & Path | Request / Query | Response JSON (additive to existing fields) |
|---|---|---|
| `GET /api/health` | — | Existing fields + `active_asr_device` (`"cuda"` \| `"cpu"`), `cuda_ready` (`bool`), `cuda_status_text` (`str`), `asr_model_loaded` (`bool`), `version` (`"0.2.0"`) |
| `GET /api/settings` | — | Existing public fields + `glossary` (`list[{"en": str, "zh": str}]`), `hf_mirror` (`bool`), `overlay_width` (`int`, `520..1200`, default `880`), `overlay_x` (`int \| null`), `overlay_y` (`int \| null`), `overlay_lines` (`int`, `1` or `2`, default `2`), `overlay_locked` (`bool`, default `false`), `vad_aggressiveness` (`str`: `"fast"` \| `"balanced"` \| `"accurate"`, default `"balanced"`), `hotkeys_enabled` (`bool`, default `true`) |
| `POST /api/settings` | Partial patch of any settings above | Returns updated public settings dict + broadcasts SSE `settings` event |
| `GET /api/models` | — | `{"ok": true, "cache_dir": str, "hf_mirror": bool, "models": [{"name": "tiny.en", "label": "...", "size_mb": 75, "downloaded": bool, "disk_mb": float, "recommended": bool, "vram_ok": bool}, ...]}` (include `tiny.en`, `base.en`, `small.en`, `medium.en`, `large-v3-turbo`) |
| `POST /api/models/preload` | `{"model": "small.en"}` | Starts background download/warmup (`202` or `200` `{"ok": true, "model": ..., "status": "downloading" \| "ready"}`), emits SSE `{"type": "model_progress", "model": str, "stage": "downloading" \| "ready" \| "error", "message": str}` |
| `POST /api/translator/test` | Optional override `{translator_mode, api_base, api_key, api_model, ollama_base, ollama_model}` (or uses saved settings) | `{"ok": true, "zh": "...", "provider": str, "elapsed_ms": int}` or `{"ok": false, "error": str}` (NEVER echoes `api_key`!) |
| `GET /api/live/history` | — | Existing fields + each segment includes `starred: bool`, `provider: str`, `asr_ms: int`, `translate_ms: int`, `device: str` |
| `PATCH /api/live/segments/<id>` (also accept `POST /api/live/segments/<id>`) | `{"starred"?: bool, "zh"?: str, "en"?: str}` | `{"ok": true, "segment": {...}}` + broadcasts SSE `subtitle` update event |
| `POST /api/live/export` | `{"format": "srt" \| "vtt" \| "markdown", "title"?: str, "starred_only"?: bool, "output_dir"?: str}` | `{"ok": true, "format": str, "file_path": str, "filename": str, "cues": int, "size_bytes": int, "content_preview": str}` (runs `_assert_no_secret_leak`!) |
| `GET /api/atlas/recent` | — | `{"ok": true, "items": [{"title", "html_path", "preview_url", "cues", "chapters", "size_bytes", "created_at"}, ...]}` (persisted/in-memory last 12 builds) |

### 2.2 SSE Event Schema (`GET /api/live/stream`)
- `{"type": "subtitle", "id": int, "start_ms": int, "end_ms": int, "en": str, "zh": str, "is_final": bool, "translating": bool, "latency_ms": int, "asr_ms": int, "translate_ms": int, "provider": str, "device": str, "starred": bool}`
  - **CRITICAL UX CONTRACT**: Stage 1 ASR emits `en` immediately with `translating: true` (preserving previous `zh` or `""`); Stage 2 Translator emits the same `id` with `zh` filled and `translating: false`! UI must upsert cleanly by `id` without flicker!
- `{"type": "audio_level", "rms": float, "peak": float, "db": float, "voiced": bool}` — emitted at `~12–15 Hz` ONLY while capturing audio (never when idle; dropped if subscriber queue is >50% full so subtitles NEVER get dropped by audio meter!).
- `{"type": "status", "running": bool, "stage": str, "message": str, "source_mode": str, "active_device": str, "cuda_ready": bool}` — ONLY emitted on actual state transitions (NOT twice per subtitle!).
- `{"type": "settings", "overlay_font_size": int, "overlay_opacity": float, "show_english": bool, "theme": str, "overlay_width": int, "overlay_lines": int, "overlay_locked": bool}`
- `{"type": "model_progress", "model": str, "stage": str, "message": str}`
- `{"type": "clear"}`

### 2.3 PyWebView Native Desktop Bridge (`app_main.py` -> `window.pywebview.api`)
Keep existing methods (`get_overlay_state`, `toggle_overlay`, `pick_media_file`, `pick_subtitle_files`, `open_path_in_explorer`, `open_in_browser`) and add:
- `set_overlay_click_through(locked: bool) -> {"ok": true, "locked": bool}`
- `reset_overlay_position() -> {"ok": true, "x": int, "y": int, "width": int, "height": int}`
- `resize_overlay_width(width: int) -> {"ok": true, "width": int}`
- `set_window_theme(theme: str) -> {"ok": true}` (updates Win11 DWM dark/light titlebar attribute `DWMWA_USE_IMMERSIVE_DARK_MODE=20` live when user toggles theme!)
- Custom JS events dispatched to main window:
  - `clipatlas-overlay-state`: `{ detail: { visible: bool, locked: bool } }`
  - `clipatlas-hotkey`: `{ detail: { action: "toggle_live" | "toggle_overlay" | "toggle_lock" | "toggle_bilingual" } }`
  - `clipatlas-file-drop`: `{ detail: { paths: string[] } }` (from WebView2 native full-path drop hook!)

---

## 3. Concrete Technical Blueprints by Owner

### Blueprint A — `@engine-100x` (`backend/*.py`, `pyproject.toml`, `tests/test_live_pipeline.py`)

#### A1. RTX 5060 Blackwell (`sm_120`) GPU Activation + Safe Fallback (`backend/asr_engine.py`, `pyproject.toml`)
1. **Install & pin Blackwell-capable cuBLAS in `.venv`**:
   - Run `.venv\Scripts\python.exe -m pip install "nvidia-cublas-cu12==12.9.2.10"` (or `uv pip install`); add optional extra `cuda = ["nvidia-cublas-cu12>=12.8,<13"]` to `pyproject.toml` and bump version to `0.2.0`.
   - **Empirically verify** `FasterWhisperASR(model_name="base.en", device_mode="auto")` loads on `cuda` (`float16`) and runs real inference on `3b1b_llm_briefly.mp4` first 15s with **zero cuBLAS/sm_120 errors**, recording exact ms latency vs CPU `int8`!
2. **Fix DLL bootstrap (`_bootstrap_cuda_dlls()`)** in `backend/asr_engine.py`:
   - Call BEFORE `import ctranslate2` / `ctypes.WinDLL`: scan and register via `os.add_dll_directory()` (keep returned handle references alive in a module-level list so Python GC never removes them!) + prepend to `os.environ["PATH"]`:
     1. Frozen dirs: `sys._MEIPASS`, `exe_dir`, `exe_dir / "_internal"`, `exe_dir / "_internal" / "nvidia" / "cublas" / "bin"`
     2. User runtime dir: `default_data_dir() / "cuda_runtime"`
     3. Venv site-packages: `Path(spec.origin).parent / "bin"` for `nvidia.cublas` (or `site-packages/nvidia/cublas/bin`)
     4. System CUDA Toolkit: `os.environ.get("CUDA_PATH")/bin` + newest `C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.*\bin`
   - Fix `_check_cublas_dll()` to require **BOTH** `cublas64_12.dll` AND `cublasLt64_12.dll` (`all(...)`, not `any(...)`!).
   - Add `medium.en` and `large-v3-turbo` to `VALID_ASR_MODELS`; support `hf_mirror: bool` (sets `os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"` when enabled, removes/restores when disabled).
3. **Fix Whisper Hallucination Guards (`backend/asr_engine.py`)**:
   - Remove the `rms < 0.03` loophole for pure boilerplate hallucinations (`"thanks for watching"`, `"subscribe"`, `"subtitles by"`, `"amara.org"`, `"[music]"`, `"♪"`) — filter them with regex regardless of BGM RMS!
   - Add `compression_ratio` filter (`> 2.4` -> drop), `repetition_penalty=1.08`, `no_repeat_ngram_size=3`, and a consecutive n-gram repetition stripper (`"the the the"` / `"you know, you know, you know"`).
   - **Disable redundant inner `vad_filter=True`** when audio already comes from our streaming Silero VAD chunker (cuts 35–65 ms/chunk wasted ONNX overhead and prevents inner VAD from eating short 0.8s utterances!). Keep `vad_filter=False` for pre-VAD chunks (or configurable).

#### A2. 100x Streaming Speech Pipeline: Silero VAD + LocalAgreement + Clause Flushing + Overlap Dedup (`backend/audio_capture.py`, `backend/live_pipeline.py`)
1. **Fix Resampler Boundary Clicks (`backend/audio_capture.py`)**:
   - Add exact fast-path for `48000 -> 16000` (all 7 WASAPI devices on this host!) with stateful FIR overlap buffer (carry last `taps-1` samples across 80ms callback frames so `np.convolve` never clicks at frame edges!).
2. **Upgrade VAD from Naive RMS to Hybrid Silero + Energy Hysteresis (`backend/audio_capture.py`)**:
   - Load Silero VAD ONNX once via `faster_whisper.vad.get_vad_model()` (already bundled in `.venv` & `dist/` — **0 MB extra deps!**), with automatic clean fallback to improved adaptive RMS if ONNX fails.
   - Run Silero probability on 32ms/64ms frames (`512` samples at 16 kHz) -> **ignores 3B1B background music completely** and detects true **0.25–0.35s breath pauses** between clauses!
   - Compute and emit `rms` + `peak` + `voiced` callback (`on_level`) at `~12–15 Hz` for the UI equalizer meter.
   - Add **soft-pause clause-aware chunking**:
     - `min_speech_s = 0.8`, soft-commit pause `0.32s` when buffered speech `>= 1.8s`, natural pause `0.45s`, hard ceiling `5.0s` (or `settings.chunk_seconds`) with `0.35s` overlap.
     - On `3b1b_llm_briefly.mp4` 60s test, forced ceiling splits should drop from **75% (`18/24`) to `< 25%`**!
3. **True Decoupled 2-Stage Pipeline + LocalAgreement + Boundary Dedup (`backend/live_pipeline.py`)**:
   - **Stage 1 (`_asr_worker_loop`)**: Consumes `AudioSegment` -> runs Whisper -> applies **word-level boundary overlap deduplication** (compare trailing 1–5 lowercase words of `_last_final_en` against leading 1–5 words of new `en`, strip exact overlap so forced splits NEVER repeat `"predict what / predict what token"`!) + **LocalAgreement stability** (for interims, track common confirmed word prefix across consecutive drafts, only re-translate when confirmed text grows by >= 3 words or >= 600ms elapsed or `is_final=True`!) -> immediately publishes SSE `subtitle` with `en` and `translating: True` -> enqueues `TranslationJob(seg_id, version, en, is_final, ...)` into `_translate_queue`.
   - **Stage 2 (`_translate_worker_loop`)**: Consumes `TranslationJob`; **coalesces/drops superseded interim jobs** for the same `seg_id` (if a newer draft or final arrived while translating, skip stale draft!); calls `translator.translate(...)` -> updates segment in `self._segments` and publishes SSE `subtitle` with `zh`, `translating: False`, `asr_ms`, `translate_ms`, `provider`!
   - **Fix EOF / Stop Race (`_handle_source_eof`)**: Never call `_shutdown_worker` directly from the source thread! Post an `_EOFSentinel(session_token)` onto `_asr_queue`, let `_asr_worker_loop` flush VAD -> push `_EOFSentinel` to `_translate_queue` -> set `idle` cleanly ONLY if `session_token == self._session_token`!
   - **Fix Status Thrashing**: Remove per-segment `_set_status("translating")` / `_set_status("listening")` spam; keep status chip steady (`正在实时翻译 [RTX 5060 CUDA]` or `[CPU int8]`).
   - **Priority SSE Queue**: In `SSEBroadcaster.publish()`, if event `type == "audio_level"` and subscriber queue is >= 40% full, drop the `audio_level` event rather than evicting a `subtitle` event!
   - **Segment Mutation & Multi-Format Export**: Support `starred`, inline edit (`PATCH /api/live/segments/<id>`), and `POST /api/live/export` (`srt`, `vtt`, `markdown` with `⭐` highlights & timestamps + secret leak guard!).

#### A3. 2.6x Faster Resilient Translator + Glossary + Provider Presets (`backend/translator.py`)
1. **Persistent Keep-Alive HTTPS Connection Pool**:
   - Implement lightweight stdlib thread-safe `_KeepAliveHostPool` wrapping `http.client.HTTPSConnection` (auto-reconnect once on `RemoteDisconnected` / `ConnectionResetError` / `BrokenPipeError`; respect `HTTPS_PROXY` if explicitly set in env via fallback to `urllib`, otherwise direct Keep-Alive which works over Win11 TUN Fake-IP at **`~252 ms`**!).
   - Keep `http_opener` injection parameter working 100% for offline unit tests!
2. **Multi-Provider Free Chain + Circuit Breaker (`mode="free"`)**:
   - Chain order (verified live on host):
     1. **`clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=en&tl=zh-CN`** (`252 ms`, JSON `["译文"]` or `[["译文","en"]]`)
     2. **`translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=zh-CN&dt=t`** (`255 ms`)
     3. **`api.mymemory.translated.net/get?q=...&langpair=en|zh-CN`** (`~880 ms`, independent non-Google fallback!)
   - **Per-provider circuit breaker**: If a provider fails 2 times in a row (e.g., 429 / 8s timeout), mark it cool-down for `45s` and skip straight to the next healthy provider (zero 8s stall on every phrase!).
   - Tighter connect/read timeouts for free mode: `3.5s` per attempt so fallback completes swiftly!
3. **Domain Glossary Support + Cache Key Fix**:
   - Default starter AI/Tech glossary (editable in Settings!):
     `[{"en": "token", "zh": "词元"}, {"en": "tokens", "zh": "词元"}, {"en": "embedding", "zh": "词嵌入"}, {"en": "attention", "zh": "注意力机制"}, {"en": "Transformer", "zh": "Transformer"}, {"en": "large language model", "zh": "大语言模型"}]`
   - In LLM modes (`openai` / `ollama`): append compact glossary instructions to `SYSTEM_PROMPT_ZH`.
   - In `free` mode: apply safe whole-word post-normalization / term-hinting (or protect untranslated terms like `Transformer` / `PyTorch` / `API` via harmless token markers where `en == zh`!) so tech subtitles read like human translations!
   - Fix `_cache_key()` to include `(cfg.mode, cfg.api_base, model_id, glossary_fingerprint, normalized_en)`!
4. **Add `test_connection()` method** (wired to `POST /api/translator/test`) + **Local Model Cache API** (`/api/models`, `/api/models/preload`) + **Recent Atlas History** (`/api/atlas/recent`) + **Auto-detect sibling `.vtt`/`.srt` files** in `atlas_bridge.py` when building from a local `.mp4` with no explicit subtitles!

---

### Blueprint B — `@ui-100x` (`app_main.py`, `ui/*`, `assets/clip_atlas_studio.ico`)

#### B1. Native Win11 Desktop Polish (`app_main.py`)
1. **Generate Crisp Multi-Resolution Custom Icon (`assets/clip_atlas_studio.ico`)**:
   - Use installed `Pillow 11.3.0` to programmatically draw a flagship Google Material 3 vector-crisp icon (rounded cobalt `#1A73E8` squircle + clean play-triangle + bilingual caption bars) at `[16, 24, 32, 48, 64, 128, 256]` sizes into `assets/clip_atlas_studio.ico` AND `ui/icon.svg`!
   - Pass `icon=str(icon_path)` to `webview.start(...)` so taskbar, Alt-Tab, and titlebar show the custom icon in both dev and frozen builds!
2. **Fix HiDPI Off-Screen Overlay Bug (`app_main.py`)**:
   - Replace `GetSystemMetrics(0/1)` with logical screen dimensions from `webview.screens[0]` (and Win32 `SystemParametersInfoW(SPI_GETWORKAREA)` divided by DPI scale so the overlay NEVER hides behind the Win11 taskbar!).
   - Persist `(overlay_x, overlay_y, overlay_width)` via debounced `overlay.events.moved` / `resized` -> `settings_store.update(...)`, clamping restored coordinates to visible virtual screen bounds on startup!
3. **True Non-Focus-Stealing, Click-Through Lockable Win11 Overlay (`app_main.py`)**:
   - Create overlay with `frameless=True, on_top=True, transparent=True, focus=False, shadow=False, resizable=True, easy_drag=False`.
   - Helper `_apply_overlay_win32_styles(hwnd, *, locked: bool)`:
     - Read `ex = GetWindowLongPtrW(hwnd, GWL_EXSTYLE)`
     - Always include `WS_EX_NOACTIVATE (0x08000000) | WS_EX_TOOLWINDOW (0x00000080) | WS_EX_TOPMOST (0x00000008)`
     - When `locked=True`: add `WS_EX_LAYERED (0x00080000) | WS_EX_TRANSPARENT (0x00000020)`
     - When `locked=False`: clear `WS_EX_TRANSPARENT`
     - Remove Win11 DWM ghost frame border: `DwmSetWindowAttribute(hwnd, 33, 1)` (`DWMWCP_DONOTROUND`) and `DwmSetWindowAttribute(hwnd, 34, 0xFFFFFFFE)` (`DWMWA_COLOR_NONE`).
     - Re-apply on `overlay.events.shown` AND `overlay.events.loaded` (countering `edgechromium.py:290`!).
     - When re-showing an existing hidden overlay, use `user32.ShowWindow(hwnd, 4)` (`SW_SHOWNOACTIVATE`) + `SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0053)` instead of `overlay.show()`!
4. **Global Win32 Hotkeys (Zero External Deps!) + Single-Instance Mutex + Clean Teardown**:
   - Dedicated daemon thread using `user32.RegisterHotKey(None, id, mods, vk)` + `GetMessageW` loop (`WM_HOTKEY = 0x0312`, cleanly terminated via `PostThreadMessageW(tid, WM_QUIT, 0, 0)` on exit!):
     - `Alt+Shift+S`: Toggle Live Start/Stop
     - `Alt+Shift+O`: Toggle Overlay Show/Hide
     - `Alt+Shift+L`: Toggle Overlay Click-Through Lock/Unlock (critical escape hatch when locked!)
     - `Alt+Shift+B`: Toggle Bilingual / ZH-Only
   - Create named mutex `Global\ClipAtlasStudioSingleInstance` (or `Local\ClipAtlasStudioSingleInstance`) — skip in `--smoke-check`!
   - Update Win11 titlebar dark/light mode live via `DwmSetWindowAttribute(main_hwnd, 20, 1 if dark else 0)` when theme switches!
   - Set `private_mode=False, storage_path=str(data_dir / "webview2")` on `webview.start(...)` for faster cold launch and persistent localStorage.
   - Hook `main_window.dom.document.events.drop` for native full-path file drop -> dispatch `clipatlas-file-drop` to JS!
   - Fix teardown deadlock: run `server.shutdown()` in a short bounded non-UI teardown path AFTER destroying overlay cleanly, ensuring zero zombie processes.

#### B2. Flagship Google Material 3 UI (`ui/index.html`, `ui/styles.css`, `ui/app.js`)
Keep the signature **clean, uncluttered 2-Tab Google Material 3 layout** (do NOT turn it into a cluttered cockpit — tuck power features cleanly into contextual toolbars & Settings Drawer!):
1. **Fix All Visual Regressions Found in Screenshots**:
   - **Snackbar Collision Fix**: Move `.snackbar` to `bottom: 84px` (clear above `.stream-footer`) OR top-center `top: 72px` (`z-index: 45`, BELOW drawer `z-index: 50`, and auto-dismiss when opening drawer!).
   - **Truthful Hardware Status Pill**: Use `/api/health` `cuda_ready` & `active_asr_device` -> show green `RTX 5060 · CUDA` when GPU active, subtle neutral `CPU int8` (with tooltip explaining GPU pack if `gpu_available && !cuda_ready`), NEVER falsely imply GPU is active!
   - **Feed Scroll Top Mask**: Subtle 14px top fade mask on `.stream-feed` so scrolled cards never look brutally sliced off (`02`, `03`).
2. **Hero Card + Live Audio Equalizer Meter**:
   - Add a sleek compact **10-bar live audio level equalizer** inside the status/audio area driven by SSE `audio_level` (`rms`/`voiced`), turning vivid Google Blue/Green when voice is detected and flat muted gray when silent — gives instant confidence that the right WASAPI speaker/headset is capturing sound!
   - Add an inline **Overlay Lock chip** (visible when overlay is open) so users can click-through lock/unlock right from the main window too!
   - Show subtle inline **latency & device pill** (`RTX 5060 · 210ms`) in stream header while live.
3. **Power-User Subtitle Feed (Clean, Zero Clutter)**:
   - Stream header compact **search input** (filters feed live by EN or ZH text) + **"仅看收藏" (`★`)** filter toggle!
   - Each `.sub-item` reveals subtle hover actions on the right: **`★` Star/Highlight**, **`✎` Inline Edit** (saves via `PATCH /api/live/segments/<id>`), **`📋` Copy single line**.
   - Smooth **"翻译中…"** subtle shimmer pulse on `.sub-zh` while Stage 1 `en` has arrived and Stage 2 `zh` is in flight (`translating: true`) — makes perceived latency feel instantaneous!
   - Bottom export bar: Primary **`保存为交互目录书`**, plus clean compact **`导出 SRT`**, **`导出 Markdown`** (highlights starred cues!), **`复制双语`**, **`清空`**.
4. **Upgraded Settings Drawer (Organized, Zero Cramp)**:
   - **Whisper & Models**: `tiny.en`, `base.en`, `small.en`, `medium.en`, `large-v3-turbo` + **Local Models list** showing downloaded status/size + 1-click **"预下载"** + **"国内镜像 (hf-mirror)"** switch + **分句灵敏度/延迟** (`chunk_seconds` slider `2.0s–5.5s`).
   - **Translation Provider Presets**: 1-click chips (`DeepSeek`, `OpenAI`, `Gemini`, `SiliconFlow`, `自定义`) auto-filling `api_base` + `api_model`, PLUS a **"测试连接"** button calling `POST /api/translator/test` and showing exact live latency (`成功 · 245ms`)!
   - **Domain Glossary (术语表)**: Compact key-value editor (`English Term` -> `中文术语`, add/delete rows, pre-populated with AI/LLM terms).
   - **Overlay Preferences**: Font size, opacity, width (`640–1100px`), 2-line rolling history switch, show English switch, **"重置悬浮窗位置"** button.
   - **Global Hotkeys Reference Card**: Clean read-only MD3 keycap pills (`Alt+Shift+S`, `Alt+Shift+O`, `Alt+Shift+L`, `Alt+Shift+B`).
5. **Upgraded Tab 2 (目录书制作)**:
   - **Drag-and-Drop Dropzone** around the input area (visual highlight on `dragover`, supports both native WebView2 `clipatlas-file-drop` full paths AND HTML5 drag fallback!).
   - **Recent Generated Atlases List** (compact cards fetched from `/api/atlas/recent` with Preview / Browser / Explorer buttons).

#### B3. Flagship Google Meet-Grade Floating Overlay (`ui/overlay.html`, `ui/overlay.js`, `ui/styles.css`)
- **Optically Balanced Geometry & Strict 0px Overlap**:
  - Balance `.overlay-chrome` (`28px`) and bottom padding (`18px`) so resting subtitles sit optically centered, while keeping `.overlay-toolbar` strictly inside `.overlay-chrome` above `.overlay-content` (**guaranteed `toolbar.bottom <= zh.top` = 0px overlap!**).
- **2-Line Rolling History Mode (`overlay_lines: 2`)**:
  - Previous finalized cue fades softly above (`0.56` opacity, smaller `14px` single-line ellipsis) while the current active cue renders bold & crisp below — solves fast `164 WPM` 3B1B reading comprehension! Toggleable `1行 / 2行` right on the hover toolbar!
- **Hover Micro-Toolbar Controls**:
  - `A-`, `A+`, `86%` (opacity cycle), `双语/仅中`, `2行/1行`, `窄/中/宽` (width cycle), **`穿透锁` (`🔓/🔒`)**, `×` close.
  - When locked (`overlay_locked=true`), show a tiny ultra-subtle `🔒 Alt+Shift+L 解锁` corner indicator at 35% opacity so the user never forgets how to unlock!
- **Instant Stage-1 Display**: When `translating: true` and `en` arrives before `zh`, immediately display crisp English with a subtle animated dot while keeping previous Chinese gently visible until new `zh` fades in (`120ms` opacity transition).

---

### Blueprint C — `@packager-qa` (`packaging/*`, `tests/test_desktop_ui_e2e.py`)

#### C1. Slimmer, Cleaner Win11 PyInstaller Spec & Installer (`packaging/*`)
1. **`packaging/clip_atlas_studio.spec`**:
   - Bind custom icon: `icon=str(ROOT / "assets" / "clip_atlas_studio.ico")` (guard with `if icon_path.is_file()`).
   - Add Windows `VSVersionInfo` (`0.2.0.0`, ProductName `ClipAtlas Studio`, FileDescription `Real-Time EN->ZH Video Subtitle Translator & Interactive Atlas Builder`).
   - **Safe Bloat Slimming** (verified against `clip-atlas` imports!):
     - **KEEP `scipy.fft` & `scipy.fftpack`** (required by `imagehash.phash` in `clip_atlas.analyze.keyframes`!).
     - **EXCLUDE unused heavy `scipy` subpackages** (saves ~30–40 MB!): `scipy.optimize`, `scipy.sparse`, `scipy.stats`, `scipy.interpolate`, `scipy.integrate`, `scipy.spatial`, `scipy.signal`, `scipy.ndimage`, `scipy.special`, `scipy.io`, `scipy.odr`, `scipy.cluster`, `scipy.misc`, plus `PIL.AvifImagePlugin` / `_avif` (`7.8 MB`!), `setuptools`, `pip`, `wheel`, `unittest`, `test`, `pydoc_data`.
   - **Explicit CUDA DLL Bundling**:
     - When `os.environ.get("CLIP_ATLAS_BUNDLE_CUDA", "1") == "1"` (default `1` if `nvidia/cublas/bin/cublas64_12.dll` + `cublasLt64_12.dll` exist in `.venv` after `@engine-100x` verifies RTX 5060!), bundle BOTH `cublas64_12.dll` and `cublasLt64_12.dll` into `nvidia/cublas/bin` (and confirm `cudnn64_9.dll` is collected from `ctranslate2`), logging exact bundle size! Also support `-NoCuda` flag in `build_win11.ps1` to produce a lean ~140 MB CPU-first installer anytime.
2. **`packaging/installer.iss` & `packaging/build_win11.ps1`**:
   - Bump default version to `0.2.0`; set `SetupIconFile=..\assets\clip_atlas_studio.ico`; set `AppMutex=ClipAtlasStudioSingleInstance`.
   - Add Inno Setup `[Code]` WebView2 Runtime registry check (`{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}` in HKLM/HKCU/WOW6432Node) with clean Chinese/English guidance if absent.
   - Add clean optional user-data cleanup prompt on uninstall (removing `%LOCALAPPDATA%\ClipAtlasStudio` only if user confirms in interactive uninstall; untouched in `/VERYSILENT` unless requested) + clean removal of Start Menu / Desktop shortcuts.
   - Extend `--smoke-check` verification in `build_win11.ps1`: verify exit 0 AND JSON `health.ok == true`, `ffmpeg_ok == true`, and check bundled `assets/clip_atlas_studio.ico` + `ui/` + `clip_atlas/render/templates/`.

#### C2. Comprehensive E2E, Real Non-Mock Speech Benchmark & Ruthless Visual QA (`tests/test_desktop_ui_e2e.py`)
1. **Expand Playwright E2E**:
   - Test Light & Dark modes, live equalizer meter animation on SSE `audio_level`, subtitle search filter, star (`★`) toggle + filter, inline cue editing persistence, SRT & Markdown & ClipAtlas HTML exports (asserting **zero `TEST_SECRET_KEY` leak** in ALL export formats!), Settings Drawer (DeepSeek preset click, glossary add/save, models list, hotkeys card, chunk slider), Tab 2 drag-drop + build + recent list, Overlay controls (A-/A+, opacity, bilingual, 2-line rolling mode, width, lock badge) + **strict 0px bounding-box assertions**:
     - `overlay_toolbar.bottom <= overlay_zh.top + 1`
     - `snackbar` does NOT overlap `.stream-footer` AND does NOT appear above open Settings Drawer!
   - **0 console errors, 0 page errors, 0 external network requests**.
2. **Real Non-Mock Live-Video Speech Verification** on `E:\chanwu\03_视频与多媒体工具\clip-atlas-demo\3b1b_llm_briefly.mp4`:
   - Feed first `25–30s` of real `3b1b_llm_briefly.mp4` (`playback_rate=0.0` or real-time) through real `MediaFileAudioSource` -> Silero VAD -> real `FasterWhisperASR` -> real `SubtitleTranslator(mode="free")` -> real `export_live_session_to_atlas`!
   - Assert: (a) actual English words from 3B1B (`"script"`, `"AI"`, `"assistant"`, `"machine"`, `"word"` etc.) recognized, (b) non-empty fluent Simplified Chinese produced, (c) record exact **active device (`CUDA` RTX 5060 vs `CPU`), ASR ms, Translate ms, total latency ms**, (d) generated `clip-atlas` HTML passes `audit_html()`!
3. **Visual QA Loop + Silent Install/Uninstall Certification**:
   - Capture all 8 upgraded views at consistent `1120x780 @2x` (main) and `920x200 @2x` (overlay) into brain dir AND mirror to `docs/screenshots/`; **inspect EVERY screenshot visually with `read_file`** and iterate with `@ui-100x` until zero clipping/overlap/cramping remains!
   - Build final `dist\ClipAtlasStudio\ClipAtlasStudio.exe` + `Output\ClipAtlasStudio-Setup-Win11-x64.exe`, run `--smoke-check`, perform real silent install into `$env:TEMP\ClipAtlasStudioInstallTest` (`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /DIR=...`), run installed `ClipAtlasStudio.exe --smoke-check` (exit 0), run `unins000.exe /VERYSILENT`, delete temp dir, and verify `git -C E:\chanwu\03_视频与多媒体工具\clip-atlas status --short` is empty!

---

## 4. Handoff Sequence & Priority Checklist

1. **`@engine-100x` starts immediately**: Install `nvidia-cublas-cu12==12.9.2.10` -> verify RTX 5060 `sm_120` GPU inference -> land 2-stage async pipeline + Silero VAD + LocalAgreement/dedup + Keep-Alive multi-provider translator + Glossary + new REST/SSE endpoints -> run `pytest tests/test_live_pipeline.py` + real 3B1B latency benchmark -> hand off `@ui-100x @packager-qa`.
2. **`@ui-100x` starts in parallel** (building strictly against Section 2 contract!): Create `assets/clip_atlas_studio.ico` -> upgrade `app_main.py` (HiDPI fix, Win32 `WS_EX_NOACTIVATE|WS_EX_TOOLWINDOW`, click-through lock, `RegisterHotKey`, geometry persistence, DWM theme/borderless, WebView2 drop, mutex, clean teardown) -> upgrade `ui/*` (fix snackbar/scroll collisions, audio equalizer, search/star/edit, SRT/MD export, presets/glossary/models/hotkeys drawer, Tab 2 dropzone/recent, 2-line lockable overlay) -> hand off `@packager-qa`.
3. **`@packager-qa` executes final build, real 3B1B E2E, visual QA loop, and silent Win11 install/uninstall certification** -> reports `@coordinator [done]`.
