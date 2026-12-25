# GitHub 高星标杆调研与 ClipAtlas Studio 架构设计基线

> **适用目标**：`E:\chanwu\03_视频与多媒体工具\clip-atlas-desktop`（基于核心库 `clip-atlas`，不修改核心仓库）  
> **运行环境**：Windows 11 家庭版（Build 26300） / NVIDIA GeForce RTX 5060 Laptop GPU（Blackwell，`sm_120`）/ PowerShell 5.1  
> **调研日期**：2026-12-23（Star 数为调研时公开搜索近似值，均附官方仓库链接以便核验）

---

## 1. GitHub 高星开源项目横向对比

围绕「**Windows 11 实时英文视频 → 中文字幕悬浮翻译**」「**流式语音识别稳定化**」「**桌面悬浮窗与现代简洁 UI**」「**离线/批量字幕处理工作流**」四个维度，筛选出 11 个高影响力标杆仓库：

| 仓库 | Stars（约） | 技术栈 / 核心引擎 | 关键定位 | 可直接复用的设计亮点 |
| --- | :---: | --- | --- | --- |
| [`SYSTRAN/faster-whisper`](https://github.com/SYSTRAN/faster-whisper) | ~27.7k | Python / CTranslate2 | 高性能本地 Whisper 推理引擎 | `float16`（GPU）/ `int8`（CPU/GPU）量化、内置 Silero VAD 过滤、显著降低显存与首字延迟 |
| [`jianchang512/pyvideotrans`](https://github.com/jianchang512/pyvideotrans) | ~20.1k | Python / PySide6 / FFmpeg | 视频翻译配音全流程工具 | 解耦式 `ASR → 翻译 → TTS → 合成` 管道；同时兼容 Ollama 本地模型与 DeepSeek/OpenAI/Gemini 等云端 LLM |
| [`pot-app/pot-desktop`](https://github.com/pot-app/pot-desktop) | ~19.3k | Tauri (Rust + Webview) | 跨平台划词翻译与 OCR 悬浮工具 | 多翻译源并行调用、`.potext` 插件清单架构、无边框透明悬浮窗与焦点/屏幕边界管理 |
| [`WEIFENG2333/VideoCaptioner`](https://github.com/WEIFENG2333/VideoCaptioner) | ~16.8k | Python / PyQt5 Fluent / CLI | 卡卡字幕助手（智能断句+LLM 译制） | 模块化 `core/{asr,split,optimize,translate,subtitle}`；传统机翻（Google/Bing/DeepLX）与 LLM 反思对齐双通道 |
| [`k2-fsa/sherpa-onnx`](https://github.com/k2-fsa/sherpa-onnx) | ~16.5k | C++ / ONNX Runtime（多语言绑定） | 纯离线端侧流式 ASR + VAD | `Silero VAD + Zipformer` 真正零依赖本地流式识别（无 GPU 亦可低延迟）；Windows 命令行需注意 UTF-8（`CHCP 65001`） |
| [`SubtitleEdit/subtitleedit`](https://github.com/SubtitleEdit/subtitleedit) | ~15.4k | C# / .NET / Avalonia UI（SE5） | 跨平台字幕编辑工业标杆 | `libse` 300+ 格式抽象、双栏「原文/译文」对照模式、多 ASR 后端可插拔（Whisper.cpp / Faster-Whisper / WhisperX） |
| [`QuentinFuxa/WhisperLiveKit`](https://github.com/QuentinFuxa/WhisperLiveKit) | ~11k+ | Python / FastAPI / WebSocket | 低延迟本地实时听写套件 | Server-agnostic 核心与协议层分离；集成 **SimulStreaming (`AlignAtt`)** 低延迟增量输出与 VAD 静音切片 |
| [`Collabora/WhisperLive`](https://github.com/Collabora/WhisperLive) | ~4.3k | Python / WebSocket / CTranslate2 | 实时流式 Whisper 服务 | Silero VAD 精细参数（阈值/最短语音/最短静音/填充）+ `no_speech_thresh` 与 `avg_logprob_thresh` 双重防幻觉 |
| [`SakiRinn/LiveCaptions-Translator`](https://github.com/SakiRinn/LiveCaptions-Translator) | ~4.3k | C# / .NET / SQLite / Fluent UI | Win11 原生实时字幕翻译器 | 自动挂载 Win11 Live Captions + 透明无边框置顶悬浮窗 + 活跃句高亮 + 上下文翻译 + 本地 SQLite 历史导出 CSV |
| [`ufal/whisper_streaming`](https://github.com/ufal/whisper_streaming) | ~3.7k | Python / Whisper / Faster-Whisper | 流式 Whisper 学术与工程基线 | **LocalAgreement** 前缀确认策略（仅当连续 $K$ 次重叠推理一致才锁定输出），有效消除实时字幕反复跳字 |
| [`s0d3s/PyAudioWPatch`](https://github.com/s0d3s/PyAudioWPatch) | ~251 | Python / PortAudio WASAPI Fork | Windows 原生系统内录（Loopback） | 零虚拟声卡直采 Win11 扬声器输出（`get_default_wasapi_loopback()`），轻量且可枚举全部环回设备 |

> **演化参考**：`ufal/whisper_streaming` 的核心思路已进一步演化为 `ufal/SimulStreaming`（结合 `AlignAtt` 策略），并被 `QuentinFuxa/WhisperLiveKit` 吸收集成；在桌面端轻量自闭环场景中，**先用 VAD 分段 + LocalAgreement 前缀稳定化**仍是最稳、最易维护、最不挑依赖的工程基线。

---

## 2. 面向本机栈的五大核心架构决策与复用方案

### 2.1 音频采集：WASAPI Loopback（`PyAudioWPatch`） vs Windows 11 Live Captions UIA Hook

| 对比维度 | WASAPI Loopback（`PyAudioWPatch`）✅ **主推** | Win11 Live Captions UIA Hook（`LiveCaptions-Translator` 模式） |
| --- | --- | --- |
| 驱动 / 虚拟声卡 | **零虚拟声卡**，直接捕获默认扬声器输出 | 零虚拟声卡（依赖系统自带 Live Captions） |
| 系统版本稳定性 | **高**：Win10/Win11 通用，不受 Build 更新破坏 | **中/低**：依赖系统 UI 自动化树结构，24H2/25H2+ 更新或语言包缺失易受影响 |
| 渲染/闪烁副作用 | 无隐藏系统窗口，无 UIA 轮询争抢主线程 | 需隐藏原生字幕窗并持续 UIA 读文本；轮询过频在 24H2/25H2 DWM 合成/HAGS 下易引发**重绘卡顿或闪烁**，需 150–300ms 节流与双缓冲 |
| 可控性与扩展性 | **完整 PCM 音频流**：可接自定义 VAD、任意 Whisper 模型、可做离线视频实时回放模拟（Demo File Simulator） | 仅能拿到黑盒文本字符串，无法调优 VAD、无法对齐精确音视频毫秒时间戳 |
| 导出 `clip-atlas` 目录书 | **天然契合**：精确 `start_ms / end_ms` 切片直接生成双语 VTT | 缺少稳定音频时间轴映射，断句与时间戳易漂移 |
| 资源占用 | 需本地 ASR（本机有 RTX 5060，完全富裕） | 极低（借用系统自带识别） |

**可复用 API 与工程要点（供 `backend/audio_capture.py` 复用）**：
- 使用 `p.get_default_wasapi_loopback()` 自动定位默认播放设备对应的环回采集端点；多设备（蓝牙耳机/外置声卡）场景通过 `p.get_loopback_device_info_generator()` 与 `p.get_wasapi_loopback_analogue_by_index(idx)` 枚举展示；命令行调试可直接运行 `python -m pyaudiowpatch`。
- **采样率与格式归一化**：WASAPI Loopback 常见输出为 44.1 kHz / 48 kHz 双声道 `float32` 或 `int16`，Whisper 要求 **16 kHz 单声道 `float32`**。建议用纯 Python / `numpy` 线性重采样（**避免引入 `scipy`**，与 `clip-atlas` 核心瘦身方向一致）。
- **静音保活与模拟回放**：当扬声器无声音输出时，部分设备 WASAPI Loopback 会阻塞等待新帧；采集线程必须支持可中断读取/超时或非阻塞回调，确保停止翻译立即响应。同时提供 FFmpeg 管道将本地 `.mp4/.mp3/.wav` 按实时或加速节拍注入同一 PCM 回调，便于一键演示与回归测试。

---

### 2.2 流式 ASR 稳定化与 RTX 5060 Blackwell 适配

借鉴 **`ufal/whisper_streaming` + `Collabora/WhisperLive` + `SYSTRAN/faster-whisper`**：

1. **VAD 静音切片 + 防幻觉守卫**（`Collabora/WhisperLive` 经验）：
   - 先过轻量级 RMS 自适应能量阈值 / Silero VAD，再送入 `faster-whisper`，避免对纯静音反复推理并消除 Whisper 经典静音幻觉（如 `"Thank you for watching."` 复读）。
   - 参考可调参数：`vad_threshold`、最短语音时长（`min_speech_duration_ms`）、最短静音断句时长（`min_silence_duration_ms`）、前后填充（`speech_pad_ms`），以及 `no_speech_thresh` / `avg_logprob_thresh` 丢弃低置信噪声段。
   - **切片节奏建议**：1.5–4.5 秒语义段 + ~0.3 秒前后重叠（overlap），配合停顿强制收尾（finalize），兼顾「出字快」与「不断词」。
2. **LocalAgreement 前缀确认（防跳字抖动）**（`ufal/whisper_streaming` 经验）：
   - 维护**已锁定前缀（final）**与**尾部草稿（draft / interim）**双态字段（通过 SSE 事件中的 `is_final: bool` 下发）。
   - 仅当相邻 $K=2$ 次重叠推理对前部词序列达成一致，或检测到句子终结/VAD 静音停顿，才将文本晋升为 `is_final=true`；未定稿尾部以半透明斜体草稿样式展示，避免整行中文翻译随英文末尾词改动而剧烈闪烁。
3. **模型与 RTX 5060 Blackwell (`sm_120`) 关键兼容检查**（极重要！）：
   - **首选档位**：`base.en`（速度与精度最均衡，默认推荐）、`tiny.en`（极速/CPU 兜底）、`small.en`（高精度英→中学习场景，RTX 5060 8GB 显存毫无压力）；统一设定 `language="en"`、`beam_size=1`、`vad_filter=True`。
   - **⚠️ Blackwell 架构踩坑预警**：NVIDIA GeForce RTX 5060 属于 Blackwell 架构（Compute Capability **`sm_120`**）。使用 CUDA 12.4/12.6 或老版本 CTranslate2 预编译轮子会报错 `sm_120 is not compatible` 或静默退化回 CPU！必须满足：
     - 宿主 NVIDIA 驱动支持 CUDA 12.8+；
     - 运行环境/依赖匹配 **`cu128` (CUDA 12.8+)** 与包含 Blackwell 支持补丁（CTranslate2 PR `#2156`）的 `ctranslate2` / `faster-whisper` 版本；
     - **零崩溃兜底策略**：启动探测 `ctranslate2.get_cuda_device_count() > 0` 后，仍须在真正加载模型或首次推理时捕获缺失 `cuBLAS`/`cuDNN` DLL 或 `sm_120` 异常，**平滑降级到 CPU `int8`**，并通过 SSE `status` 事件明确告知前端当前运行设备（切忌弹窗崩溃或假死）。
   - **异步懒加载**：模型加载期间必须先发出 `stage: "loading_model"` 状态（中文提示「正在加载语音模型…」），防止主界面与启动阶段卡顿。
   - **未来轻量备选**：若后续需要无 NVIDIA 显卡机器超低功耗离线实时识别，可参考 `k2-fsa/sherpa-onnx` 的 `Silero VAD + Zipformer` 方案作为可选 ASR 插件后端。

---

### 2.3 低延迟 EN→ZH 三层可插拔翻译架构

综合 **`SakiRinn/LiveCaptions-Translator` + `WEIFENG2333/VideoCaptioner` + `jianchang512/pyvideotrans` + 本地 NMT 基准**：

| 层级 | 模式 | 依赖与密钥 | 典型单句延迟 | 优缺点与适用场景 |
| --- | --- | --- | :---: | --- |
| **Tier 1（默认）** | 免配置直译（`free`） | 零 Key，Google Translate 公开端点 `translate_a/single`（`client=gtx&sl=en&tl=zh-CN`） | ~150–400 ms（取决于网络） | **开箱即用**，首次启动零配置门槛；需配 `timeout=8`、限流重试与失败降级 |
| **Tier 2（本地隐私）** | Ollama 本地 LLM（`ollama`）或可选 CTranslate2 本地 NMT | 零外网、零 API 费用（Ollama `http://127.0.0.1:11434/api/chat`；或未来可选 `opus-mt-en-zh` / `nllb-200-distilled-600M`） | Ollama: 取决于量化模型；`opus-mt-en-zh`: CPU ~25–50 ms；`NLLB-600M INT8`: GPU ~20–60 ms / CPU ~50–200 ms | 离线可用、无速率限制；⚠️ 注意 **`NLLB-200` 为 `CC-BY-NC 4.0` 非商用许可**，且 `opus-mt-en-zh` 译文偏生硬，商业/高品质分发优先选 Ollama 或云端 LLM |
| **Tier 3（高品质）** | OpenAI 兼容 LLM API（`openai`） | 用户自填 Base URL / Key / Model（DeepSeek / Gemini / OpenAI 等） | ~300–900 ms | **语义与术语准确度最高**，适合技术讲座与专业视频精看 |
| **附加（兜底）** | 仅英文字幕（`passthrough`） | 零网络、零依赖 | ~0 ms | 断网或纯练听力场景，零延迟直出英文流式字幕 |

**防抖与上下文一致性三板斧**：
1. **双句滚动上下文（2-Sentence Rolling Context）**：LLM 模式（`openai` / `ollama`）在 System Prompt 中约束「`仅输出自然流畅的简体中文字幕，不要解释`」，附带最近 2 句已定稿 `en → zh` 对话作为上下文锚点（参考 `LiveCaptions-Translator` 与 `VideoCaptioner` 术语一致性策略），显著减少代词误译与专有名词前后跳变。
2. **LRU / 前缀缓存**：内置有界 LRU 翻译缓存；对于相同或重复的草稿片段直接命中缓存，避免高频打爆免费端点与 API 配额。
3. **草稿节流与终稿锁定**：对 `is_final=false` 的草稿设置去抖/节流（如合并短时间高频变更或仅在新增单词达到阈值后请求），而 `is_final=true` 终稿立即翻译并锁定写入历史记录与缓存，避免屏幕剧烈闪烁。
4. **安全底线**：`api_key` 仅持久化至 `%LOCALAPPDATA%\ClipAtlasStudio\settings.json`，前端用密码框遮蔽，**绝不写入日志或导出的 `clip-atlas` HTML 目录书**。

---

### 2.4 Google Material 3 主窗口 + Google Meet 风格悬浮字幕 UX

综合 **Google Meet Live Captions 交互设计 + `pot-app/pot-desktop` + `SakiRinn/LiveCaptions-Translator`**：

1. **主窗口：2 秒一眼看懂的极简 Google Material 3 双标签结构**
   - 参考 Google Translate × NotebookLM 的克制留白风格：亮色默认（画布 `#F8FAFD`、纯白卡片 `#FFFFFF`、`1px solid #E1E5EC` 细描边、主色 `#1A73E8`、录制态 `#D93025`），一键切换 Google Dark MD3（`#131314` / `#1E1F20` / `#A8C7FA`）。
   - **仅保留 2 个核心 Segmented Tabs**（`实时翻译` / `目录书制作`，对应最初构想的「实时翻译字幕」与「生成目录书」），所有高级参数（Whisper 模型档位、CUDA/CPU、API Key、悬浮窗默认值）全部收进右上角默认折叠的 **设置抽屉（Slide-over Drawer）**，杜绝传统工具满屏仪表盘与按钮墙。
   - **100% 离线素材**：使用内联 SVG 图标与系统字体回退栈（`Segoe UI Variable`, `Segoe UI`, `Microsoft YaHei UI`），**零外链 Google Fonts / CDN**。
   - **闭环体验**：主窗口底部操作条一键 **`保存为交互目录书`**，把本场实时双语记录转为规范双语 `.vtt`，直接调用 `clip_atlas.pipeline.run_build_pipeline` 输出单文件交互 HTML 目录书。
2. **悬浮字幕窗：Google Meet 底部半透明深色胶囊（Translucent Dark Pill）**
   - **视觉层级**：深色毛玻璃胶囊（如 `rgba(20, 22, 26, 0.86)`，大圆角 `16px` + 极淡边框），兼顾视频画面剧烈明暗变化下的高对比可读性与边缘通透感；不遮挡视频核心人物与画面主体。
   - **文字排版**：**中文主译文在上**（醒目纯白加粗，如 `22px`），**英文原文在下**（柔和次级灰 `#C4C7C5`，如 `14px`）；**未定稿流式草稿**使用半透明/斜体弱化样式，定稿瞬间平滑转正，眼睛几乎无跳动疲劳。
   - **极简悬停微工具栏**：默认完全隐藏任何边框与按钮，仅鼠标悬停（Hover）时浮现右上角微控件：拖拽区域（`pywebview-drag-region`）、`A- / A+` 字号、透明度循环、双语/仅中文切换、`×` 关闭。
3. **Win11 WebView2 透明悬浮窗专项避坑清单**：
   - **点击穿透与悬停交互的权衡**：PyWebView 的 `transparent=True` 仅解决视觉透明，**不会自动穿透鼠标事件**。若未来升级「点击穿透（Click-Through）」模式，需通过 Win32 `GWL_EXSTYLE` 叠加 `WS_EX_LAYERED | WS_EX_TRANSPARENT`；但启用后整窗所有像素均穿透，因此必须在鼠标悬停微工具栏区域时动态移除 `WS_EX_TRANSPARENT`（或提供主窗口/快捷键切换开关）。
   - **Win11 DWM 圆角与细灰边伪影**：Win11 默认给窗口施加 DWM 圆角和阴影，透明无边框窗体边缘可能漏出淡灰轮廓，需在 CSS 中保留安全内边距，或在 Win32 层处理无框阴影属性。
   - **混合 DPI 多屏缩放**：笔记本外接显示器常见 `125% / 150% / 100%` 混合缩放，悬浮窗尺寸与定位应依赖相对视口单位（`vw/vh`）与主屏可用工作区计算，避免字幕被任务栏遮挡或越界。
   - **XSS 安全**：所有来自 ASR 与翻译 API 的动态字幕必须使用 **`textContent` 纯 DOM 更新**，严禁拼装 `innerHTML`。

---

### 2.5 Windows 11 打包与分发：PyInstaller `--onedir` + PyWebView + Inno Setup 6

结合 `clip-atlas` 既有打包评估结论与 Win11 工程实践：

1. **首选轻量后端服务**：使用 Python 标准库 **`ThreadingHTTPServer`** 提供本地 `127.0.0.1` HTTP API + SSE `/api/live/stream` + 静态 `ui/` 与本地媒体 `Range` 播放，避免引入 FastAPI/uvicorn 额外依赖膨胀；配合 `pywebview` 直接复用 Win11 内置 **Edge WebView2**，免捆绑 150MB+ Chromium/Qt 运行时。
2. **坚持 `--onedir`，严禁 `--onefile`**：
   - `--onefile` 每次启动需将数百 MB 文件解压到 `%TEMP%`，不仅冷启动慢，还极易触发 Windows Defender 误报；
   - `--onedir` 配合 `console=False` 启动快、目录清晰、杀软友好，再由 Inno Setup 6 `lzma` 压缩打包为单个 `.exe` 安装包。
3. **PyInstaller 关键 `.spec` 配置**：
   - 必选 `hiddenimports`：`webview.platforms.edgechromium`, `clr_loader`, `pythonnet`（PyWebView Win11 必备）、`pyaudiowpatch`, `faster_whisper`, `ctranslate2`, `clip_atlas`, `pysubs2`, `charset_normalizer`, `PIL`, `pydantic`, `jinja2`；
   - 明确 `datas`：打包 `ui/` 与 `clip_atlas/render/templates/`，以及 `ffmpeg.exe` / `ffprobe.exe`（注意若面向公开发布，优先选用 LGPL 动态库构建而非 GPL 静态大包）；
   - 排除开发期巨无霸：`pytest`, `playwright`, `mypy`, `ruff`, `tkinter`, `matplotlib`。
4. **Inno Setup 6 安装器最佳实践**：
   - 默认按当前用户免管理员静默权限安装：`PrivilegesRequired=lowest`，目标目录 `%LOCALAPPDATA%\Programs\ClipAtlasStudio`（不弹 UAC 即可安装）；
   - 64 位架构声明：`ArchitecturesAllowed=x64compatible`、`ArchitecturesInstallIn64BitMode=x64compatible`；
   - **WebView2 检测兜底**：虽 Win11 家庭版默认自带 Edge WebView2，仍建议在 `[Code]` 段检测官方注册表项 `{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}`，缺失时才按需提示/调用微软 Evergreen Bootstrapper 静默补齐；
   - **自动化冒烟校验**：构建脚本 `build_win11.ps1` 务必先执行 `dist\ClipAtlasStudio\ClipAtlasStudio.exe --smoke-check`（拉起服务验证 `/api/health` 返回 200 并退出 `0`），再调用 `ISCC.exe` 编译安装包并输出文件体积与 SHA-256。

---

## 3. 推荐分层数据流图

```mermaid
flowchart LR
    A["Win11 系统声音 (WASAPI Loopback)\n或 本地视频模拟 (FFmpeg Pipe)"] --> B["16kHz 单声道归一化\n+ VAD 静音切片 (1.5-4.5s + 0.3s 重叠)"]
    B --> C["faster-whisper 流式推理\n(RTX 5060 cu128 float16 / CPU int8 自动降级)"]
    C --> D["LocalAgreement 双态稳定化\n(is_final 锁定 / draft 尾部草稿)"]
    D --> E["3 层可插拔 EN→ZH 翻译\n(Free 直译 / Ollama / OpenAI 2句上下文 + LRU 缓存)"]
    E --> F["stdlib ThreadingHTTPServer\nSSE /api/live/stream"]
    F --> G["MD3 主窗口 (实时翻译 | 目录书制作)"]
    F --> H["Win11 置顶半透明悬浮字幕胶囊\n(中上英下 · 悬停微控件)"]
    E --> I["一键导出双语 VTT\n→ clip-atlas 交互 HTML 目录书"]
```

---

## 4. 关键参考链接

- `SYSTRAN/faster-whisper`: <https://github.com/SYSTRAN/faster-whisper>
- `jianchang512/pyvideotrans`: <https://github.com/jianchang512/pyvideotrans>
- `pot-app/pot-desktop`: <https://github.com/pot-app/pot-desktop>
- `WEIFENG2333/VideoCaptioner`: <https://github.com/WEIFENG2333/VideoCaptioner>
- `k2-fsa/sherpa-onnx`: <https://github.com/k2-fsa/sherpa-onnx>
- `SubtitleEdit/subtitleedit`: <https://github.com/SubtitleEdit/subtitleedit>
- `QuentinFuxa/WhisperLiveKit`: <https://github.com/QuentinFuxa/WhisperLiveKit>
- `Collabora/WhisperLive`: <https://github.com/Collabora/WhisperLive>
- `SakiRinn/LiveCaptions-Translator`: <https://github.com/SakiRinn/LiveCaptions-Translator>
- `ufal/whisper_streaming`: <https://github.com/ufal/whisper_streaming>
- `s0d3s/PyAudioWPatch`: <https://github.com/s0d3s/PyAudioWPatch>
