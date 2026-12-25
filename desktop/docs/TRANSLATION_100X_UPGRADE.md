# ClipAtlas Studio — 100× Natural Subtitle Translation Architecture & Usage Guide

> **Target**: `ClipAtlas Studio` (`desktop/`, branch `desktop-studio`)  
> **Goal**: Eliminate literal "翻译腔" (stiff machine-translation prose) and deliver smooth, native spoken-Chinese subtitles in real time — across **Zero-Key Enhanced Free**, **100% Offline Local AI (`HY-MT1.5-1.8B` / Ollama / LM Studio)**, and **Cloud LLM / Dedicated MT** engines — while preserving the ultra-slim `46.4 MB` Windows 11 footprint and zero-bug reliability.

---

## 1. Root Causes Solved

Previously, EN→ZH live translation felt stiff ("太生硬，读着特别别扭") due to three compounding issues:

1. **Mid-clause chopping before translation**: `chunk_seconds=2.4` + `subtitle_mode="fast"` disabled pending holds and weakened retroactive stitching, splitting head-initial English mid-phrase (`between / of / that / which`) before translating into head-final Chinese.
2. **Stateless literal NMT default**: Sentence-isolated Google NMT had no cross-sentence context, ignored plural/translated glossary terms, and produced literal idioms (`dropped a lecture` → `放弃了讲座`, `hits different` → `产生不同的结果`, `no-brainer` → `理所当然的`).
3. **Under-engineered LLM path**: Generic 2-line prompt, fake `user/assistant` chat-turn context replay (causing small/reasoning models to echo prior turns), parallel out-of-order context commits, no `<think>` tag stripping or `think: false` control, no hallucination sanity validation, and blank subtitles on API errors.

---

## 2. Upgraded Architecture Overview

```mermaid
flowchart LR
    A["WASAPI / Video PCM\n+ Silero VAD"] --> B["Faster-Whisper ASR\n(Glossary Prompt + CUDA beam=2)"]
    B --> C["Micro-Hold Dangling Stitcher\n+ ASR Filler/Stutter Cleanup"]
    C --> D["Track 1: Instant Live MT\n(<280ms zero-lag display)"]
    D --> E["Track 2: Ordered Context Polish\n(Sliding N=5 EN+ZH Window)"]
    E --> F["Anti-Hallucination Guard\n+ Auto Free Fallback"]
    F --> G["Netflix ZH Typography\n+ SSE subtitle_update (0px flicker)"]
```

### Key Engineering Pillars
1. **Semantic Utterance Stitching (Zero Lag + Complete Clauses)**:
   - Micro-holds ONLY hard-dangling tails (`between`, `of`, `the`, `that`, `which`, `< 3` words, `<= 900 ms`), while restoring smart Tier-2 in-place merging (`<= 1600 ms`, `<= 22` words) even in `fast` lip-sync mode.
   - Cleans ASR hesitation fillers (`um`, `uh`, `ah`, repeated stutters) before translation while preserving meaningful discourse markers (`honestly`, `at the end of the day`, `I mean`).
   - Injects budgeted active glossary terms (`<= 120` chars) into Whisper `initial_prompt` and uses `beam_size=2` on CUDA for cleaner punctuation and technical terminology.
2. **Two-Pass Dual-Track Refinement**:
   - **Pass 1 (Instant Track)**: Streams readable subtitles immediately so live video stays in sync.
   - **Pass 2 (Ordered Context Polish)**: Runs sequentially in strict `seg_id` order with a read-only `<context>` window (default `N=5` deduplicated `(en, zh)` turns), resolving cross-sentence pronouns, speaker register, idioms, and ASR homophones, then updates cues in-place via SSE `subtitle_update` (`refined: true`) without flicker or overwriting user edits (`edited: true`).
   - **On-Demand Batch Polish**: Click **「润色全部字幕」** (`POST /api/live/retranslate`) before exporting SRT / Markdown / ClipAtlas HTML.
3. **Model-Aware Prompting & 4 Style Profiles**:
   - **`colloquial` (口语字幕，默认)**: Natural Chinese spoken phrasing, idiom localization, passive/"的"-stack removal.
   - **`tech_podcast` (科技播客)**: Preserves mainstream English acronyms (`Transformer`, `PyTorch`, `KV Cache`, `LoRA`) with clean CJK-Latin spacing.
   - **`academic` (学术严谨)**: Faithful terminology and formal register.
   - **`concise` (极简快读)**: Compact high-WPM subtitle rhythm (~16–22 chars/line).
   - Dedicated prompt adapters for **General LLMs** (structured `<glossary>/<context>/<current>` XML + `think: false` for Qwen3), **Tencent `HY-MT1.5` / `Hunyuan-MT`** (official terminology & context templates), and **Alibaba `Qwen-MT`** (`extra_body.translation_options`).
4. **Anti-Hallucination & Zero-Blank Reliability**:
   - Deterministic zero-HTTP fast guards for empty strings, already-Chinese text, and pure numbers/URLs/symbols.
   - Strict sanitizer stripping `<think>...</think>` reasoning blocks, code fences, chatty preambles (`译文：`), translator notes, and outer quotes.
   - Sanity checks rejecting English echo, `>2.2×` length explosions, prompt tag leakage, and degenerate character loops — paired with a per-provider circuit breaker (`2` fails → `30s` cooldown) and automatic `fallback_to_free` so subtitles never go blank.
   - Context-fingerprinted bounded LRU cache (`maxlen=512`) so short ambiguous utterances (`"It works."`, `"That's huge."`) never return stale cross-topic translations.
   - Netflix Simplified Chinese subtitle typography (`subtitle_punctuation="clean"` strips trailing `。`/`，`, preserves `？`/`！`/`……`; `"standard"` keeps full punctuation for Markdown notes).

---

## 3. Supported Translation Engines & Quick Setup Tips

| Tier | Preset ID | Endpoint / Default Model | Key Required | Best For |
|---|---|---|---|---|
| **Default Zero-Config** | `free` | Enhanced `clients5` → `gtx` → `mymemory` + Glossary Protection & Post-Repair | **No** | Instant out-of-the-box use with zero setup |
| **Best Offline Local** | `local_mt` | `http://127.0.0.1:18181/v1` · **`HY-MT1.5-1.8B`** (`Q4_K_M`, ~1.13 GB, ~1.8 GB VRAM) | **No** | 100% offline privacy, ~180 ms/line on RTX Vulkan/CUDA; opt-in 1-click deploy in Settings |
| **Local Multi-Model** | `ollama` | `http://127.0.0.1:11434` · `qwen3:4b` (auto `think: false`) / LM Studio `1234` | **No** | Users already running Ollama / LM Studio / `llama-server` (click **「扫描本地 AI」**) |
| **Best Free Cloud MT** | `siliconflow` | `https://api.siliconflow.cn/v1` · `tencent/Hunyuan-MT-7B` | Free Key | Free/ultra-low-cost WMT25 champion MT with direct China low latency |
| **Best Spoken Fluency** | `deepseek` | `https://api.deepseek.com/v1` · `deepseek-chat` (V3) | API Key | Most natural idiomatic Chinese, slang localization, and ASR typo repair |
| **Dedicated Cloud MT** | `qwen_mt` | `https://dashscope.aliyuncs.com/compatible-mode/v1` · `qwen-mt-flash` | API Key | Native `translation_options` domain & glossary steering, ~250–450 ms |
| **Fast Cloud LLMs** | `qwen` / `gemini` / `groq` / `openrouter` / `openai` / `custom` | OpenAI-compatible `/v1/chat/completions` | API Key *(exempt on localhost)* | Flexible cloud or self-hosted endpoints |

### Recommended Setups for Windows 11 Users
1. **Zero API Cost + Maximum Offline Quality (Recommended for RTX / modern laptops)**:
   - Open **设置 (Settings)** → **本地离线 AI 翻译** → click **「一键部署本地 HY-MT1.5 (1.1GB)」** (downloads standalone Vulkan `llama-server` + `HY-MT1.5-1.8B-Q4_K_M.gguf` into `%LOCALAPPDATA%\ClipAtlasStudio\local_mt\`, keeping the core installer ultra-slim).
   - Click **「测试连接」** to verify latency, then **「保存设置」**. Click **「停止释放显存」** anytime to reclaim VRAM.
2. **Already Running Ollama or LM Studio**:
   - Open **设置** → click **「扫描本地 AI」** → click any detected model chip (e.g. `qwen3:4b` or `qwen2.5:3b`) → click **「测试连接」** → **「保存设置」**.
3. **Best Cloud Quality at Near-Zero Cost**:
   - Choose **SiliconFlow** (`tencent/Hunyuan-MT-7B`) or **DeepSeek** (`deepseek-chat`) preset, paste your API key (stored strictly in local `%LOCALAPPDATA%\ClipAtlasStudio\settings.json`, never logged or exported), select **口语字幕** or **科技播客**, and click **「测试连接」**.
4. **One-Click Pre-Export Polish**:
   - After watching a video, click **「润色全部字幕」** in the bottom bar of Tab 1 to run a clean sliding-window pass across the entire transcript before exporting **SRT**, **Markdown**, or an interactive **ClipAtlas HTML** book.
