# ClipAtlas Studio v0.3.0 (Win11 Desktop + Real-Time EN→ZH Subtitle Translator)

**ClipAtlas Studio** 是基于 `clip-atlas` 构建的 **Windows 11 极致轻量化桌面应用**：一边播放任意英文视频，一边通过 Win11 原生 WASAPI Loopback（零虚拟声卡）实时识别并翻译为电影级双语悬浮中文字幕，看完一键导出为 `clip-atlas` 交互式离线 HTML 目录书、双语 `.srt` / `.vtt` 或 Markdown 笔记。

## 核心亮点

- **极致轻量化（`46.44 MB` 安装包 / `72 MB` 闲置内存）**
  - 基础安装包不含 735 MB NVIDIA cuBLAS 冗余，采用 PyInstaller `--onedir` 精细剪枝（纯 NumPy Type-II DCT 替代 SciPy、零 PyAV 冗余）+ Inno Setup 6 `lzma2/ultra64` 固实压缩。
  - **按需 RTX GPU 加速**：自动探测本机 CUDA 12 / 并在设置抽屉支持 **1 键按需安装/卸载 RTX GPU 加速包**，在 RTX 5060 Laptop GPU 上实测 25 秒英文原声平均流式 ASR 延迟 **`70.2 ms`**（单遍 57× 实时）；无独显自动无缝回退 CPU `int8`。
  - **真实内存回收**：采用 Win11 `PrivateWorkingSetSize` 实时监控，停止后空闲自动卸载模型与显存（默认 120s），并支持 1 键手动释放。
- **电影级防闪屏悬浮双语字幕**
  - **语义整句聚合 + 稳态防闪模式**：基于 Silero VAD (`silero_vad_v6.onnx`) + 残句续接合并，彻底消除半句截断与草稿反复改写。
  - **智能阅读停留队列（`SubtitleReadingBuffer`）**：按中文字数保证每句阅读停留时长（`慢读` / `标准` / `紧跟` 三档），默认 **`2 行`（支持 `1 / 2 / 3 行`）平滑上滑滚动**，底部独立听写微条绝不覆写已定稿中文。
  - **悬停定格 + 秒级回看 + 鼠标穿透**：鼠标悬停自动定格阅读；滚轮 / `◀ ▶` / 全局快捷键 **`Alt+Shift+↑ / ↓`** 回看最近 40 句；**`Alt+Shift+L`** 开启真 Win32 鼠标穿透锁定（`WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT`），全屏看视频绝不抢焦点、不误触进度条。
- **Google Material 3 极简桌面界面**
  - 仅「**实时翻译**」+「**目录书制作**」两栏，浅色/深色主题一键切换，支持实时字幕搜索、⭐ 标星重点、双击原地校对、以及 `HTML / SRT / VTT / Markdown` 四格式导出。
  - 三级英译中引擎：免配置 Keep-Alive 直译（带多源熔断回退）、OpenAI / DeepSeek / Qwen / Gemini 兼容 API（3 句上下文 + 可编辑术语表 Glossary）、本地 Ollama。

## 界面预览

| 主界面（Google MD3 浅色） | 悬浮双语字幕（2 行滚动 + 独立听写条） |
| :---: | :---: |
| ![Main Light](docs/screenshots/01_live_light_main.png) | ![Overlay 2-Line](docs/screenshots/06_overlay_2line_rolling_draft.png) |

| 悬停定格 + 零遮挡微工具栏 | 轻量化与加速管理设置抽屉 |
| :---: | :---: |
| ![Overlay Hover Freeze](docs/screenshots/07_overlay_hover_freeze_toolbar.png) | ![Lightweight Settings](docs/screenshots/03_settings_drawer_lightweight.png) |

## 本地运行与打包（Windows 11）

```powershell
cd desktop
uv sync --extra dev --extra build
# 如需本机开发期直接启用 RTX CUDA 12 加速（可选）：
# uv sync --extra dev --extra build --extra cuda

# 启动桌面应用
.\.venv\Scripts\python.exe app_main.py

# 运行全量测试（21 项：后端 + Playwright 停留压测 + 真实语音验收）
.\.venv\Scripts\pytest.exe -vv tests/test_live_pipeline.py tests/test_desktop_ui_e2e.py

# 一键构建超轻量 Win11 安装包（需安装 Inno Setup 6）
powershell -ExecutionPolicy Bypass -File packaging\build_win11.ps1
```

## 文档与验收报告

- [GitHub 高星同类项目调研与架构借鉴](docs/GITHUB_BENCHMARK_AND_ARCHITECTURE.md)
- [Neon XHigh 深度审核与 100x 改造蓝图](docs/NEON_DEEP_AUDIT_AND_100X_PLAN.md)
- [v0.3.0 极致瘦身与可读性实测报告](docs/V03_LIGHTWEIGHT_AND_READABILITY_REPORT.md)
