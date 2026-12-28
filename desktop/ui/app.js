/* ==========================================================================
   ClipAtlas Studio — Main Desktop Window Controller (v0.2.0)
   Pure DOM APIs (textContent & createElement only, zero unsafe innerHTML)
   ========================================================================== */

(function () {
  "use strict";

  const PACE_LABELS = {
    brisk: "实时",
    balanced: "标准",
    relaxed: "慢读",
  };
  const PACE_ORDER = ["brisk", "balanced", "relaxed"];
  const SUBTITLE_EXTS = new Set([".vtt", ".srt", ".ass"]);
  const STYLE_META = {
    colloquial: {
      id: "colloquial",
      label: "口语字幕",
      hint: "地道中文影视口语，重构英文语序、自然化习语，彻底告别生硬直译。",
    },
    tech_podcast: {
      id: "tech_podcast",
      label: "科技播客",
      hint: "保留主流英文技术术语（Transformer / PyTorch / KV Cache），轻松科普讲解语气。",
    },
    academic: {
      id: "academic",
      label: "学术严谨",
      hint: "忠实传达学术概念与逻辑关系，术语准确、用词克制严谨。",
    },
    concise: {
      id: "concise",
      label: "极简快读",
      hint: "适合高语速英文视频，凝练字幕字数（约 16–22 字），一眼扫清重点。",
    },
  };
  const DEFAULT_PRESETS = {
    free: {
      id: "free",
      label: "免配置直译",
      translator_mode: "free",
      api_base: "",
      api_model: "",
      needs_key: false,
    },
    deepseek: {
      id: "deepseek",
      label: "DeepSeek",
      translator_mode: "openai",
      api_base: "https://api.deepseek.com/v1",
      api_model: "deepseek-chat",
      needs_key: true,
    },
    siliconflow: {
      id: "siliconflow",
      label: "SiliconFlow",
      translator_mode: "openai",
      api_base: "https://api.siliconflow.cn/v1",
      api_model: "tencent/Hunyuan-MT-7B",
      needs_key: true,
    },
    qwen_mt: {
      id: "qwen_mt",
      label: "通义 Qwen-MT",
      translator_mode: "openai",
      api_base: "https://dashscope.aliyuncs.com/compatible-mode/v1",
      api_model: "qwen-mt-flash",
      needs_key: true,
    },
    qwen: {
      id: "qwen",
      label: "通义千问",
      translator_mode: "openai",
      api_base: "https://dashscope.aliyuncs.com/compatible-mode/v1",
      api_model: "qwen-turbo-latest",
      needs_key: true,
    },
    gemini: {
      id: "gemini",
      label: "Gemini",
      translator_mode: "openai",
      api_base: "https://generativelanguage.googleapis.com/v1beta/openai",
      api_model: "gemini-2.0-flash",
      needs_key: true,
    },
    groq: {
      id: "groq",
      label: "Groq",
      translator_mode: "openai",
      api_base: "https://api.groq.com/openai/v1",
      api_model: "llama-3.3-70b-versatile",
      needs_key: true,
    },
    openrouter: {
      id: "openrouter",
      label: "OpenRouter",
      translator_mode: "openai",
      api_base: "https://openrouter.ai/api/v1",
      api_model: "deepseek/deepseek-chat-v3-0324",
      needs_key: true,
    },
    openai: {
      id: "openai",
      label: "OpenAI",
      translator_mode: "openai",
      api_base: "https://api.openai.com/v1",
      api_model: "gpt-4o-mini",
      needs_key: true,
    },
    ollama: {
      id: "ollama",
      label: "本地 Ollama",
      translator_mode: "ollama",
      ollama_base: "http://127.0.0.1:11434",
      ollama_model: "qwen3:4b",
      needs_key: false,
    },
    local_mt: {
      id: "local_mt",
      label: "本地 HY-MT1.5",
      translator_mode: "openai",
      api_base: "http://127.0.0.1:18181/v1",
      api_model: "HY-MT1.5-1.8B",
      needs_key: false,
    },
    custom: {
      id: "custom",
      label: "自定义 API",
      translator_mode: "openai",
      api_base: "",
      api_model: "",
      needs_key: true,
    },
  };

  const DEFAULT_MODEL_META = {
    "tiny.en": {
      id: "tiny.en",
      name: "tiny.en · 极速响应",
      size_hint: "~75 MB",
      speed_badge: "极速",
      quality_badge: "入门",
      cached: false,
    },
    "base.en": {
      id: "base.en",
      name: "base.en · 均衡推荐",
      size_hint: "~145 MB",
      speed_badge: "快速",
      quality_badge: "均衡",
      cached: false,
    },
    "small.en": {
      id: "small.en",
      name: "small.en · 高精度",
      size_hint: "~480 MB",
      speed_badge: "较快",
      quality_badge: "高精度",
      cached: false,
    },
    "distil-medium.en": {
      id: "distil-medium.en",
      name: "distil-medium.en · 专业英文蒸馏",
      size_hint: "~780 MB",
      speed_badge: "较快",
      quality_badge: "专业级",
      cached: false,
    },
    "large-v3-turbo": {
      id: "large-v3-turbo",
      name: "large-v3-turbo · 旗舰多语",
      size_hint: "~1.6 GB",
      speed_badge: "GPU推荐",
      quality_badge: "旗舰精度",
      cached: false,
    },
  };

  const state = {
    activeTab: "live",
    theme: "light",
    running: false,
    liveToggling: false,
    stage: "idle",
    overlayVisible: false,
    overlayLocked: false,
    overlayPopup: null,
    autoScroll: true,
    demoAvailable: false,
    demoMediaPath: "",

    // Hardware & live performance / lightweight runtime telemetry
    gpuAvailable: false,
    gpuName: "",
    cudaReady: false,
    cudaRuntimeInstalled: false,
    cudaRuntimeSource: "none",
    cudaRuntimeMb: 0,
    cudaInstalling: false,
    cudaInstallPercent: 0,
    cudaInstallMessage: "",
    cudaStatusText: "",
    asrModelLoaded: false,
    memoryRssMb: 0,
    activeDevice: "idle",
    activeDeviceLabel: "",
    lastLatencyMs: 0,

    // Audio meter & silence tracking
    silenceStartTs: 0,
    lastSilentSeconds: 0,

    // Live subtitle store & filters
    segments: new Map(), // key(str) -> segment object
    segmentOrder: [],    // ordered array of string keys
    searchQuery: "",
    starFilterOnly: false,
    editingSegId: null,

    // Models & Presets
    modelsMap: Object.assign({}, DEFAULT_MODEL_META),
    presetsMap: Object.assign({}, DEFAULT_PRESETS),
    stylesMap: Object.assign({}, STYLE_META),

    // Local Offline AI & Managed HY-MT1.5 State
    detectedLocalServers: [],
    localMt: {
      installed: false,
      running: false,
      downloading: false,
      progress: 0,
      stage: "idle",
      base_url: "http://127.0.0.1:18181/v1",
      model_id: "HY-MT1.5-1.8B",
      model_name: "HY-MT1.5-1.8B",
      size_gb: 1.13,
      vram_gb: 1.8,
      gpu_backend: "vulkan",
      error: "",
      message: "",
    },
    localMtPollTimer: null,
    retranslatingAll: false,

    // Settings
    settings: {
      asr_model: "base.en",
      device_mode: "auto",
      translator_mode: "free",
      translator_preset: "free",
      api_base: "https://api.openai.com/v1",
      api_key_set: false,
      api_key_masked: "",
      api_model: "gpt-4o-mini",
      ollama_base: "http://127.0.0.1:11434",
      ollama_model: "qwen3:4b",
      translation_style: "colloquial",
      translation_context_window: 5,
      two_pass_refine: true,
      fallback_to_free: true,
      subtitle_punctuation: "clean",
      asr_filler_cleanup: true,
      chunk_seconds: 2.4,
      subtitle_mode: "fast",
      reading_pace: "brisk",
      min_hold_ms: 1800,
      idle_unload_s: 120,
      overlay_font_size: 22,
      overlay_opacity: 0.86,
      overlay_width: 900,
      overlay_lines: 2,
      overlay_locked: false,
      show_english: true,
      hf_mirror: true,
      glossary: "",
      theme: "light",
    },
    drawerOverlayWidth: 900,
    drawerOverlayLines: 2,
    drawerReadingPace: "brisk",
    drawerSubtitleMode: "fast",
    drawerTranslatorMode: "free",
    drawerTranslatorPreset: "free",
    drawerTranslationStyle: "colloquial",
    clearApiKeyPending: false,
    selectedSubtitlePaths: [],
    lastLiveExport: null,
    lastAtlasBuild: null,
    selectedRecentPath: "",
    previewTarget: null,
    sse: null,
    sseRetryTimer: null,
    snackbarTimer: null,
  };

  // ---------- DOM References ----------
  const dom = {
    html: document.documentElement,
    hwBadge: document.getElementById("hw-badge"),
    hwBadgeText: document.getElementById("hw-badge-text"),
    tabBtnLive: document.getElementById("tab-btn-live"),
    tabBtnAtlas: document.getElementById("tab-btn-atlas"),
    panelLive: document.getElementById("panel-live"),
    panelAtlas: document.getElementById("panel-atlas"),
    topDestTitle: document.getElementById("top-dest-title"),
    railFabBtn: document.getElementById("rail-fab-btn"),
    railFabPlay: document.getElementById("rail-fab-icon-play"),
    railFabStop: document.getElementById("rail-fab-icon-stop"),
    supportingOpenSettingsBtn: document.getElementById("supporting-open-settings-btn"),
    themeToggleBtn: document.getElementById("theme-toggle-btn"),
    iconMoon: document.getElementById("icon-moon"),
    iconSun: document.getElementById("icon-sun"),
    settingsOpenBtn: document.getElementById("settings-open-btn"),

    // Tab 1: Live
    liveToggleBtn: document.getElementById("live-toggle-btn"),
    liveToggleLabel: document.getElementById("live-toggle-label"),
    liveIconPlay: document.getElementById("live-btn-icon-play"),
    liveIconStop: document.getElementById("live-btn-icon-stop"),
    overlayToggleBtn: document.getElementById("overlay-toggle-btn"),
    overlayLockBtn: document.getElementById("overlay-lock-btn"),
    overlayLockLabel: document.getElementById("overlay-lock-label"),
    lockIconOpen: document.getElementById("lock-icon-open"),
    lockIconClosed: document.getElementById("lock-icon-closed"),
    demoLiveBtn: document.getElementById("demo-live-btn"),
    demoLiveLabel: document.getElementById("demo-live-label"),
    liveStatusChip: document.getElementById("live-status-chip"),
    liveStatusText: document.getElementById("live-status-text"),
    liveMeter: document.getElementById("live-meter"),
    modelProgressBanner: document.getElementById("model-progress-banner"),
    modelProgressText: document.getElementById("model-progress-text"),
    silenceHint: document.getElementById("silence-hint"),
    silenceHintText: document.getElementById("silence-hint-text"),
    deviceSelect: document.getElementById("device-select"),
    refreshDevicesBtn: document.getElementById("refresh-devices-btn"),
    translatorSelect: document.getElementById("translator-select"),
    styleSelect: document.getElementById("style-select"),

    // Feed Header & Stream
    segmentCount: document.getElementById("segment-count"),
    quickPaceBtn: document.getElementById("quick-pace-btn"),
    quickPaceLabel: document.getElementById("quick-pace-label"),
    feedSearchInput: document.getElementById("feed-search-input"),
    feedSearchClear: document.getElementById("feed-search-clear"),
    feedStarFilter: document.getElementById("feed-star-filter"),
    feedStarFilterLabel: document.getElementById("feed-star-filter-label"),
    autoscrollBtn: document.getElementById("autoscroll-btn"),
    liveFeed: document.getElementById("live-feed"),
    liveEmptyState: document.getElementById("live-empty-state"),
    feedFilterEmpty: document.getElementById("feed-filter-empty"),
    scrollBottomPill: document.getElementById("scroll-bottom-pill"),
    liveExportBanner: document.getElementById("live-export-banner"),
    liveExportText: document.getElementById("live-export-text"),
    liveExportPreviewBtn: document.getElementById("live-export-preview-btn"),
    liveExportBrowserBtn: document.getElementById("live-export-browser-btn"),
    liveExportFolderBtn: document.getElementById("live-export-folder-btn"),
    liveFooter: document.getElementById("live-footer"),
    exportAtlasBtn: document.getElementById("export-atlas-btn"),
    retranslateAllBtn: document.getElementById("retranslate-all-btn"),
    retranslateAllLabel: document.getElementById("retranslate-all-label"),
    exportSrtBtn: document.getElementById("export-srt-btn"),
    exportMdBtn: document.getElementById("export-md-btn"),
    copySubtitlesBtn: document.getElementById("copy-subtitles-btn"),
    clearLiveBtn: document.getElementById("clear-live-btn"),

    // Tab 2: Atlas Builder
    atlasSteps: document.getElementById("atlas-steps"),
    atlasDropzone: document.getElementById("atlas-dropzone"),
    atlasInput: document.getElementById("atlas-input"),
    pickMediaBtn: document.getElementById("pick-media-btn"),
    browserMediaFallback: document.getElementById("browser-media-fallback"),
    pickSubsBtn: document.getElementById("pick-subs-btn"),
    selectedSubsChips: document.getElementById("selected-subs-chips"),
    chipDownload: document.getElementById("chip-download"),
    chipRss: document.getElementById("chip-rss"),
    atlasTitleInput: document.getElementById("atlas-title-input"),
    atlasBuildBtn: document.getElementById("atlas-build-btn"),
    atlasProgress: document.getElementById("atlas-progress"),
    atlasProgressText: document.getElementById("atlas-progress-text"),
    atlasResultCard: document.getElementById("atlas-result-card"),
    atlasResultTitle: document.getElementById("atlas-result-title"),
    atlasResultMeta: document.getElementById("atlas-result-meta"),
    atlasPreviewBtn: document.getElementById("atlas-preview-btn"),
    atlasBrowserBtn: document.getElementById("atlas-browser-btn"),
    atlasFolderBtn: document.getElementById("atlas-folder-btn"),
    atlasRecentList: document.getElementById("atlas-recent-list"),
    atlasRecentEmpty: document.getElementById("atlas-recent-empty"),
    refreshRecentBtn: document.getElementById("refresh-recent-btn"),

    // Settings Drawer
    drawerBackdrop: document.getElementById("drawer-backdrop"),
    settingsDrawer: document.getElementById("settings-drawer"),
    settingsCloseBtn: document.getElementById("settings-close-btn"),
    settingsCancelBtn: document.getElementById("settings-cancel-btn"),
    settingsSaveBtn: document.getElementById("settings-save-btn"),
    pacePills: document.getElementById("pace-pills"),
    setSubtitleMode: document.getElementById("set-subtitle-mode"),
    runtimeCard: document.getElementById("runtime-card"),
    runtimeModeBadge: document.getElementById("runtime-mode-badge"),
    runtimeRssVal: document.getElementById("runtime-rss-val"),
    runtimeModelState: document.getElementById("runtime-model-state"),
    runtimeStatusDesc: document.getElementById("runtime-status-desc"),
    releaseMemoryBtn: document.getElementById("release-memory-btn"),
    installCudaBtn: document.getElementById("install-cuda-btn"),
    cudaProgressWrap: document.getElementById("cuda-progress-wrap"),
    cudaProgressText: document.getElementById("cuda-progress-text"),
    cudaProgressPct: document.getElementById("cuda-progress-pct"),
    cudaProgressFill: document.getElementById("cuda-progress-fill"),
    setIdleUnload: document.getElementById("set-idle-unload"),
    setAsrModel: document.getElementById("set-asr-model"),
    modelSizeBadge: document.getElementById("model-size-badge"),
    modelSpeedBadge: document.getElementById("model-speed-badge"),
    modelQualityBadge: document.getElementById("model-quality-badge"),
    modelCacheBadge: document.getElementById("model-cache-badge"),
    setDeviceMode: document.getElementById("set-device-mode"),
    setHwHint: document.getElementById("set-hw-hint"),
    setHfMirror: document.getElementById("set-hf-mirror"),
    presetPills: document.getElementById("preset-pills"),
    openaiFieldsGroup: document.getElementById("openai-fields-group"),
    ollamaFieldsGroup: document.getElementById("ollama-fields-group"),
    apiKeyField: document.getElementById("api-key-field"),
    noKeyBanner: document.getElementById("no-key-banner"),
    noKeyBannerText: document.getElementById("no-key-banner-text"),
    setApiBase: document.getElementById("set-api-base"),
    setApiModel: document.getElementById("set-api-model"),
    setApiKey: document.getElementById("set-api-key"),
    clearApiKeyBtn: document.getElementById("clear-api-key-btn"),
    toggleKeyVis: document.getElementById("toggle-key-vis"),
    setOllamaBase: document.getElementById("set-ollama-base"),
    setOllamaModel: document.getElementById("set-ollama-model"),
    testTranslatorBtn: document.getElementById("test-translator-btn"),
    testTranslatorLabel: document.getElementById("test-translator-label"),
    translatorTestResult: document.getElementById("translator-test-result"),
    testResultBadge: document.getElementById("test-result-badge"),
    testResultMeta: document.getElementById("test-result-meta"),
    testResultZh: document.getElementById("test-result-zh"),
    testResultEn: document.getElementById("test-result-en"),
    localAiCard: document.getElementById("local-ai-card"),
    detectLocalBtn: document.getElementById("detect-local-btn"),
    localServersList: document.getElementById("local-servers-list"),
    localMtStatusBadge: document.getElementById("local-mt-status-badge"),
    localMtStatusDesc: document.getElementById("local-mt-status-desc"),
    localMtInstallBtn: document.getElementById("local-mt-install-btn"),
    localMtStopBtn: document.getElementById("local-mt-stop-btn"),
    localMtProgressWrap: document.getElementById("local-mt-progress-wrap"),
    localMtProgressText: document.getElementById("local-mt-progress-text"),
    localMtProgressPct: document.getElementById("local-mt-progress-pct"),
    localMtProgressFill: document.getElementById("local-mt-progress-fill"),
    setTranslationStyle: document.getElementById("set-translation-style"),
    translationStyleHint: document.getElementById("translation-style-hint"),
    setContextWindow: document.getElementById("set-context-window"),
    setTwoPassRefine: document.getElementById("set-two-pass-refine"),
    setSubtitlePunctuation: document.getElementById("set-subtitle-punctuation"),
    setAsrFillerCleanup: document.getElementById("set-asr-filler-cleanup"),
    setFallbackToFree: document.getElementById("set-fallback-to-free"),
    setGlossary: document.getElementById("set-glossary"),
    setOverlayWidth: document.getElementById("set-overlay-width"),
    setOverlayLines: document.getElementById("set-overlay-lines"),
    setOverlaySize: document.getElementById("set-overlay-size"),
    setOverlaySizeVal: document.getElementById("set-overlay-size-val"),
    setOverlayOpacity: document.getElementById("set-overlay-opacity"),
    setOverlayOpacityVal: document.getElementById("set-overlay-opacity-val"),
    setShowEnglish: document.getElementById("set-show-english"),
    setOverlayLocked: document.getElementById("set-overlay-locked"),

    // Preview Modal & Snackbar
    previewModal: document.getElementById("preview-modal"),
    previewModalTitle: document.getElementById("preview-modal-title"),
    previewOpenBrowserBtn: document.getElementById("preview-open-browser-btn"),
    previewCloseBtn: document.getElementById("preview-close-btn"),
    previewIframe: document.getElementById("preview-iframe"),
    snackbar: document.getElementById("snackbar"),
  };

  // ---------- Utilities ----------
  function hasPyWebView() {
    return Boolean(window.pywebview && window.pywebview.api);
  }

  async function apiFetch(url, options) {
    const init = Object.assign({ headers: {} }, options || {});
    if (init.body && typeof init.body === "object") {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(init.body);
    }
    const resp = await fetch(url, init);
    let data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = { ok: false, error: "服务响应解析失败 (" + resp.status + ")" };
    }
    if (!resp.ok || (data && data.ok === false)) {
      const err = new Error((data && data.error) || "请求失败 (" + resp.status + ")");
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function formatTimeMs(ms) {
    const totalSec = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    const hrs = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    const mm = String(mins).padStart(2, "0");
    const ss = String(secs).padStart(2, "0");
    return hrs > 0 ? String(hrs) + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function basename(pathStr) {
    if (!pathStr) return "";
    const parts = String(pathStr).split(/[\\/]/);
    return parts[parts.length - 1] || pathStr;
  }

  function extname(pathStr) {
    const base = basename(pathStr);
    const idx = base.lastIndexOf(".");
    return idx >= 0 ? base.slice(idx).toLowerCase() : "";
  }

  function hideSnackbar() {
    if (state.snackbarTimer) {
      window.clearTimeout(state.snackbarTimer);
      state.snackbarTimer = null;
    }
    if (dom.snackbar) {
      dom.snackbar.classList.remove("is-visible");
    }
  }

  function showSnackbar(message) {
    if (!dom.snackbar) return;
    dom.snackbar.textContent = String(message || "");
    dom.snackbar.classList.add("is-visible");
    if (state.snackbarTimer) {
      window.clearTimeout(state.snackbarTimer);
    }
    state.snackbarTimer = window.setTimeout(function () {
      dom.snackbar.classList.remove("is-visible");
    }, 2800);
  }

  async function copyPlainText(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch (_err) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
  }

  function createSvgIcon(pathD, size) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", String(size || 16));
    svg.setAttribute("height", String(size || 16));
    svg.setAttribute("fill", "currentColor");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", pathD);
    svg.appendChild(path);
    return svg;
  }

  // ---------- Truthful Hardware & Live Performance Pill ----------
  function shortGpuName(raw) {
    if (!raw) return "CUDA GPU";
    return String(raw)
      .replace(/^NVIDIA\s+GeForce\s+/i, "")
      .replace(/\s+Laptop\s+GPU$/i, "")
      .trim();
  }

  function renderPerfPill() {
    const rawLabel = (state.activeDeviceLabel || "").trim();
    const usableLabel = rawLabel && rawLabel !== "未加载" && rawLabel !== "idle" ? rawLabel : "";
    let label = "";
    let isGpu = false;

    if (state.activeDevice === "cuda" || (state.activeDevice === "idle" && state.cudaReady)) {
      isGpu = true;
      label = usableLabel || shortGpuName(state.gpuName) || "CUDA GPU";
    } else if (state.activeDevice === "cpu") {
      label = usableLabel || "CPU int8";
    } else {
      label = "CPU int8";
    }

    // Keep badge crisp: strip verbose suffixes, append truthful latency & RAM RSS
    let compactLabel = label.replace(/\s*·\s*CUDA\s+float16/i, "").trim();
    const parts = [compactLabel];
    if (state.lastLatencyMs > 0) {
      parts.push(String(Math.round(state.lastLatencyMs)) + "ms");
    }
    if (state.memoryRssMb > 0) {
      parts.push(String(Math.round(state.memoryRssMb)) + " MB");
    }

    dom.hwBadgeText.textContent = parts.join(" · ");
    dom.hwBadge.classList.toggle("is-gpu", isGpu);
    dom.hwBadge.classList.toggle("is-active", state.running && state.lastLatencyMs > 0);

    const memNote = state.memoryRssMb > 0 ? " | 当前内存占用 " + String(Math.round(state.memoryRssMb)) + " MB" : "";
    if (state.gpuAvailable && !state.cudaReady) {
      dom.hwBadge.title = "检测到 " + (state.gpuName || "NVIDIA GPU") + "，当前使用轻量 CPU int8 推理" + memNote;
    } else if (isGpu) {
      dom.hwBadge.title = "CUDA GPU 加速已就绪: " + (state.gpuName || "CUDA") + memNote;
    } else {
      dom.hwBadge.title = "当前推理设备: " + compactLabel + memNote;
    }
  }

  function renderRuntimeCard() {
    if (!dom.runtimeCard) return;

    const rss = Number(state.memoryRssMb) || 0;
    dom.runtimeRssVal.textContent = rss > 0 ? "内存 " + String(Math.round(rss)) + " MB" : "内存 -- MB";
    dom.runtimeModelState.textContent = state.asrModelLoaded ? "模型已常驻" : "模型待机释放";
    dom.runtimeModelState.classList.toggle("is-loaded", state.asrModelLoaded);

    if (state.cudaReady) {
      dom.runtimeModeBadge.textContent = "GPU CUDA · " + shortGpuName(state.gpuName);
      dom.runtimeModeBadge.classList.add("is-gpu");
    } else {
      dom.runtimeModeBadge.textContent = "轻量 CPU int8";
      dom.runtimeModeBadge.classList.remove("is-gpu");
    }

    if (state.cudaStatusText) {
      dom.runtimeStatusDesc.textContent = state.cudaStatusText;
    } else if (state.cudaReady && state.cudaRuntimeInstalled) {
      const mbStr = state.cudaRuntimeMb > 0 ? " (" + String(Math.round(state.cudaRuntimeMb)) + " MB)" : "";
      dom.runtimeStatusDesc.textContent = "已安装按需 RTX CUDA 加速包" + mbStr + "，可随时移除以回收磁盘空间。";
    } else if (state.cudaReady) {
      dom.runtimeStatusDesc.textContent = "已自动启用本机 CUDA 加速环境，无需额外占用安装包体积。";
    } else if (state.gpuAvailable) {
      dom.runtimeStatusDesc.textContent = "检测到 " + (state.gpuName || "NVIDIA GPU") + "，当前运行轻量 CPU 模式；可一键按需下载 CUDA 加速包。";
    } else {
      dom.runtimeStatusDesc.textContent = "当前运行超轻量 CPU int8 推理模式，空闲时自动卸载模型释放内存。";
    }

    dom.releaseMemoryBtn.disabled = state.running;

    if (state.cudaInstalling) {
      dom.installCudaBtn.disabled = true;
      dom.installCudaBtn.textContent = "正在安装加速包…";
      dom.installCudaBtn.classList.remove("is-remove");
      dom.cudaProgressWrap.classList.remove("hidden");
      const pct = Math.max(0, Math.min(100, Math.round(Number(state.cudaInstallPercent) || 0)));
      dom.cudaProgressPct.textContent = String(pct) + "%";
      dom.cudaProgressFill.style.width = String(pct) + "%";
      dom.cudaProgressText.textContent = state.cudaInstallMessage || "正在下载 RTX CUDA 加速运行库…";
    } else {
      dom.cudaProgressWrap.classList.add("hidden");
      if (state.cudaRuntimeInstalled) {
        dom.installCudaBtn.disabled = false;
        const sizeNote = state.cudaRuntimeMb > 0 ? " (" + String(Math.round(state.cudaRuntimeMb)) + " MB)" : "";
        dom.installCudaBtn.textContent = "移除 GPU 加速包" + sizeNote;
        dom.installCudaBtn.classList.add("is-remove");
      } else if (state.cudaReady) {
        dom.installCudaBtn.disabled = true;
        dom.installCudaBtn.textContent = "系统 CUDA 已就绪";
        dom.installCudaBtn.classList.remove("is-remove");
      } else if (state.gpuAvailable) {
        dom.installCudaBtn.disabled = false;
        dom.installCudaBtn.textContent = "安装 RTX GPU 加速包";
        dom.installCudaBtn.classList.remove("is-remove");
      } else {
        dom.installCudaBtn.disabled = true;
        dom.installCudaBtn.textContent = "未检测到 RTX GPU";
        dom.installCudaBtn.classList.remove("is-remove");
      }
    }
  }

  function applyRuntimePayload(data) {
    if (!data) return;
    if (typeof data.memory_rss_mb === "number" && data.memory_rss_mb >= 0) {
      state.memoryRssMb = data.memory_rss_mb;
    }
    if (typeof data.asr_model_loaded === "boolean") {
      state.asrModelLoaded = data.asr_model_loaded;
    }
    if (typeof data.gpu_available === "boolean") state.gpuAvailable = data.gpu_available;
    if (typeof data.gpu_name === "string") state.gpuName = data.gpu_name;
    if (typeof data.cuda_ready === "boolean") state.cudaReady = data.cuda_ready;
    else if (typeof data.cublas_available === "boolean") state.cudaReady = data.cublas_available;
    if (typeof data.cuda_runtime_installed === "boolean") {
      state.cudaRuntimeInstalled = data.cuda_runtime_installed;
    }
    if (typeof data.cuda_runtime_source === "string") {
      state.cudaRuntimeSource = data.cuda_runtime_source;
    }
    if (typeof data.cuda_runtime_mb === "number") {
      state.cudaRuntimeMb = data.cuda_runtime_mb;
    }
    if (typeof data.cuda_installing === "boolean") {
      state.cudaInstalling = data.cuda_installing;
    }
    if (typeof data.cuda_install_percent === "number") {
      state.cudaInstallPercent = data.cuda_install_percent;
    }
    if (typeof data.cuda_install_message === "string") {
      state.cudaInstallMessage = data.cuda_install_message;
    }
    if (typeof data.cuda_status_text === "string") {
      state.cudaStatusText = data.cuda_status_text;
    }
    if (data.asr_device_active) {
      state.activeDevice = String(data.asr_device_active).toLowerCase();
    }
    if (data.asr_device_label) {
      state.activeDeviceLabel = String(data.asr_device_label);
    }
    if (typeof data.last_latency_ms === "number" && data.last_latency_ms > 0) {
      state.lastLatencyMs = data.last_latency_ms;
    }
    renderPerfPill();
    renderRuntimeCard();
  }

  async function loadRuntimeStatus() {
    try {
      const data = await apiFetch("/api/runtime/status");
      applyRuntimePayload(data);
    } catch (_err) {
      renderRuntimeCard();
    }
  }

  async function releaseModelMemory() {
    dom.releaseMemoryBtn.disabled = true;
    try {
      const res = await apiFetch("/api/runtime/release-memory", {
        method: "POST",
        body: {},
      });
      applyRuntimePayload(res);
      showSnackbar(
        res.message ||
          (res.freed_mb > 0
            ? "已释放约 " + String(Math.round(res.freed_mb)) + " MB 内存"
            : "模型内存已释放")
      );
    } catch (err) {
      showSnackbar("释放内存失败: " + err.message);
    } finally {
      renderRuntimeCard();
    }
  }

  async function toggleCudaRuntimePack() {
    if (state.cudaInstalling) return;
    dom.installCudaBtn.disabled = true;
    try {
      if (state.cudaRuntimeInstalled) {
        const res = await apiFetch("/api/runtime/remove-cuda", {
          method: "POST",
          body: {},
        });
        applyRuntimePayload(res);
        showSnackbar(res.message || "已移除 RTX GPU 加速包");
      } else {
        state.cudaInstalling = true;
        state.cudaInstallPercent = 2;
        state.cudaInstallMessage = "正在连接下载 RTX CUDA 加速包…";
        renderRuntimeCard();
        const res = await apiFetch("/api/runtime/install-cuda", {
          method: "POST",
          body: {},
        });
        applyRuntimePayload(res);
        if (res.message) {
          showSnackbar(res.message);
        }
      }
    } catch (err) {
      state.cudaInstalling = false;
      showSnackbar("GPU 加速包操作失败: " + err.message);
    } finally {
      loadRuntimeStatus();
    }
  }

  function renderQuickPaceUI(pace) {
    const key = PACE_LABELS[pace] ? pace : "brisk";
    if (dom.quickPaceLabel) {
      dom.quickPaceLabel.textContent = "节奏: " + PACE_LABELS[key];
    }
    if (dom.quickPaceBtn) {
      dom.quickPaceBtn.classList.toggle("is-active", key === "brisk" || key === "relaxed");
    }
  }

  function setDrawerReadingPaceUI(pace) {
    const key = PACE_LABELS[pace] ? pace : "balanced";
    state.drawerReadingPace = key;
    if (!dom.pacePills) return;
    const btns = dom.pacePills.querySelectorAll(".seg-opt");
    for (let i = 0; i < btns.length; i += 1) {
      btns[i].classList.toggle("is-active", btns[i].dataset.pace === key);
    }
  }

  function setDrawerSubtitleModeUI(mode) {
    const norm = String(mode || "").toLowerCase() === "fast" ? "fast" : "steady";
    state.drawerSubtitleMode = norm;
    if (!dom.setSubtitleMode) return;
    const btns = dom.setSubtitleMode.querySelectorAll(".seg-opt");
    for (let i = 0; i < btns.length; i += 1) {
      btns[i].classList.toggle("is-active", btns[i].dataset.mode === norm);
    }
  }

  // ---------- Theme Management ----------
  function applyTheme(theme, persistBackend) {
    const normalized = theme === "dark" ? "dark" : "light";
    state.theme = normalized;
    state.settings.theme = normalized;
    dom.html.setAttribute("data-theme", normalized);

    if (normalized === "dark") {
      dom.iconMoon.classList.add("hidden");
      dom.iconSun.classList.remove("hidden");
    } else {
      dom.iconSun.classList.add("hidden");
      dom.iconMoon.classList.remove("hidden");
    }

    if (hasPyWebView() && typeof window.pywebview.api.set_window_theme === "function") {
      window.pywebview.api.set_window_theme(normalized).catch(function () {});
    }

    try {
      window.localStorage.setItem("clipatlas_theme", normalized);
    } catch (_e) {}

    if (persistBackend) {
      apiFetch("/api/settings", {
        method: "POST",
        body: { theme: normalized },
      }).catch(function () {});
    }
  }

  // ---------- Tab Switching ----------
  function switchTab(tabName) {
    const isLive = tabName !== "atlas";
    state.activeTab = isLive ? "live" : "atlas";

    dom.tabBtnLive.classList.toggle("is-active", isLive);
    dom.tabBtnLive.setAttribute("aria-selected", String(isLive));
    dom.panelLive.classList.toggle("hidden", !isLive);

    dom.tabBtnAtlas.classList.toggle("is-active", !isLive);
    dom.tabBtnAtlas.setAttribute("aria-selected", String(!isLive));
    dom.panelAtlas.classList.toggle("hidden", isLive);

    if (dom.topDestTitle) {
      dom.topDestTitle.textContent = isLive ? "实时双语同传" : "交互式目录书";
    }
    if (!isLive) {
      loadRecentAtlases();
    }
  }

  // ---------- Audio Equalizer Meter & Silence Hint ----------
  function resetAudioMeter() {
    if (!dom.liveMeter) return;
    dom.liveMeter.classList.remove("is-speaking");
    const bars = dom.liveMeter.querySelectorAll(".eq-bar");
    for (let i = 0; i < bars.length; i += 1) {
      bars[i].style.height = "4px";
    }
    state.silenceStartTs = 0;
    state.lastSilentSeconds = 0;
    dom.silenceHint.classList.add("hidden");
  }

  function updateAudioMeter(payload) {
    if (!dom.liveMeter || !payload) return;
    const rms = Math.max(0, Number(payload.rms) || 0);
    const peak = Math.max(0, Number(payload.peak) || 0);
    const speaking = Boolean(payload.speaking || payload.voiced || rms >= 0.012);
    const energy = Math.min(1, Math.max(rms * 5.2, peak * 1.35));

    dom.liveMeter.classList.toggle("is-speaking", speaking);
    const weights = [0.55, 0.85, 1.0, 0.82, 0.52];
    const bars = dom.liveMeter.querySelectorAll(".eq-bar");
    for (let i = 0; i < bars.length; i += 1) {
      const jitter = speaking ? 0.85 + ((Date.now() / 70 + i * 1.7) % 0.3) : 1.0;
      const h = Math.round(4 + Math.min(1, energy * weights[i] * jitter) * 12);
      bars[i].style.height = String(Math.max(4, Math.min(16, h))) + "px";
    }

    // Track silence duration for gentle non-intrusive hint (>5s silence during live capture)
    let silentSec = typeof payload.silent_seconds === "number" ? payload.silent_seconds : -1;
    if (silentSec < 0) {
      if (speaking || !state.running) {
        state.silenceStartTs = 0;
        silentSec = 0;
      } else {
        if (!state.silenceStartTs) {
          state.silenceStartTs = Date.now();
        }
        silentSec = (Date.now() - state.silenceStartTs) / 1000;
      }
    }
    state.lastSilentSeconds = silentSec;

    const showSilence =
      state.running &&
      state.stage === "listening" &&
      !speaking &&
      silentSec >= 5.0;
    dom.silenceHint.classList.toggle("hidden", !showSilence);
  }

  // ---------- Live Status & Controls ----------
  function updateLiveStatusUI(running, stage, message, meta) {
    state.running = Boolean(running);
    state.stage = stage || (state.running ? "listening" : "idle");

    if (meta) {
      if (meta.active_device && meta.active_device !== "idle") {
        state.activeDevice = String(meta.active_device).toLowerCase();
      }
      if (meta.active_device_label) {
        state.activeDeviceLabel = String(meta.active_device_label);
      }
      if (typeof meta.cuda_ready === "boolean") {
        state.cudaReady = meta.cuda_ready;
      }
      if (typeof meta.last_latency_ms === "number" && meta.last_latency_ms > 0) {
        state.lastLatencyMs = meta.last_latency_ms;
      }
      if (typeof meta.memory_rss_mb === "number" && meta.memory_rss_mb > 0) {
        state.memoryRssMb = meta.memory_rss_mb;
      }
      if (typeof meta.asr_model_loaded === "boolean") {
        state.asrModelLoaded = meta.asr_model_loaded;
      }
    }

    dom.liveToggleBtn.classList.toggle("btn-primary", !state.running);
    dom.liveToggleBtn.classList.toggle("btn-live-stop", state.running);
    dom.liveIconPlay.classList.toggle("hidden", state.running);
    dom.liveIconStop.classList.toggle("hidden", !state.running);
    dom.liveToggleLabel.textContent = state.running ? "停止翻译" : "开始实时翻译";
    if (dom.railFabBtn) {
      dom.railFabBtn.classList.toggle("is-recording", state.running);
      dom.railFabBtn.setAttribute("aria-pressed", String(state.running));
      if (dom.railFabPlay) dom.railFabPlay.classList.toggle("hidden", state.running);
      if (dom.railFabStop) dom.railFabStop.classList.toggle("hidden", !state.running);
    }
    dom.demoLiveBtn.disabled = state.running;

    const isLoadingModel = state.stage === "loading_model" || state.stage === "downloading_model";
    dom.modelProgressBanner.classList.toggle("hidden", !isLoadingModel);
    if (isLoadingModel) {
      dom.modelProgressText.textContent =
        message || (state.stage === "downloading_model" ? "正在下载 Whisper 语音识别模型…" : "正在加载语音识别模型…");
    }

    if (!state.running) {
      resetAudioMeter();
      pruneDraftSegmentsUI();
    }

    dom.liveStatusChip.classList.remove("is-ready", "is-live", "is-loading", "is-error");
    let displayMsg = message || "";

    if (state.stage === "error") {
      dom.liveStatusChip.classList.add("is-error");
      displayMsg = displayMsg || "实时翻译发生异常";
    } else if (isLoadingModel) {
      dom.liveStatusChip.classList.add("is-loading");
      displayMsg = displayMsg || "正在加载语音模型…";
    } else if (state.running) {
      dom.liveStatusChip.classList.add("is-live");
      if (!displayMsg) {
        displayMsg = state.stage === "translating" ? "正在实时翻译字幕…" : "正在监听扬声器音频…";
      }
    } else {
      dom.liveStatusChip.classList.add("is-ready");
      displayMsg = displayMsg || "就绪 · 监听系统音频";
    }

    dom.liveStatusText.textContent = displayMsg;
    renderPerfPill();
    renderRuntimeCard();
  }

  function updateOverlayButtonUI(visible) {
    state.overlayVisible = Boolean(visible);
    dom.overlayToggleBtn.classList.toggle("is-active", state.overlayVisible);
    dom.overlayToggleBtn.setAttribute("aria-pressed", String(state.overlayVisible));
  }

  function updateOverlayLockUI(locked) {
    state.overlayLocked = Boolean(locked);
    state.settings.overlay_locked = state.overlayLocked;
    dom.overlayLockBtn.classList.toggle("is-active", state.overlayLocked);
    dom.overlayLockBtn.setAttribute("aria-pressed", String(state.overlayLocked));
    dom.lockIconOpen.classList.toggle("hidden", state.overlayLocked);
    dom.lockIconClosed.classList.toggle("hidden", !state.overlayLocked);
    dom.overlayLockLabel.textContent = state.overlayLocked ? "已穿透锁定" : "穿透锁";
    if (dom.setOverlayLocked) {
      dom.setOverlayLocked.checked = state.overlayLocked;
    }
  }

  // ---------- Live Subtitle Feed Rendering (Pure DOM APIs) ----------
  function countStarredSegments() {
    let n = 0;
    for (let i = 0; i < state.segmentOrder.length; i += 1) {
      const seg = state.segments.get(state.segmentOrder[i]);
      if (seg && seg.starred) n += 1;
    }
    return n;
  }

  function segmentMatchesFilters(seg) {
    if (!seg) return false;
    if (state.starFilterOnly && !seg.starred) return false;
    if (state.searchQuery) {
      const q = state.searchQuery.toLowerCase();
      const zh = String(seg.zh || "").toLowerCase();
      const en = String(seg.en || "").toLowerCase();
      if (zh.indexOf(q) === -1 && en.indexOf(q) === -1) {
        return false;
      }
    }
    return true;
  }

  function applyFeedFilters() {
    let visibleCount = 0;
    for (let i = 0; i < state.segmentOrder.length; i += 1) {
      const key = state.segmentOrder[i];
      const seg = state.segments.get(key);
      const row = dom.liveFeed.querySelector('[data-seg-id="' + key + '"]');
      if (!row) continue;
      const matches = segmentMatchesFilters(seg);
      row.classList.toggle("hidden", !matches);
      if (matches) visibleCount += 1;
    }

    const total = state.segmentOrder.length;
    const filtering = Boolean(state.searchQuery) || state.starFilterOnly;
    dom.liveEmptyState.classList.toggle("hidden", total > 0);
    dom.feedFilterEmpty.classList.toggle("hidden", !(total > 0 && filtering && visibleCount === 0));
  }

  function updateSegmentMetaUI() {
    let finalCount = 0;
    for (let i = 0; i < state.segmentOrder.length; i += 1) {
      const seg = state.segments.get(state.segmentOrder[i]);
      if (seg && seg.is_final !== false && !seg.is_draft_only) {
        finalCount += 1;
      }
    }
    const starred = countStarredSegments();
    dom.segmentCount.textContent = String(finalCount) + " 句";
    dom.feedStarFilterLabel.textContent = starred > 0 ? "仅看星标 (" + starred + ")" : "仅看星标";
    dom.liveFooter.classList.toggle("hidden", finalCount === 0);
    applyFeedFilters();
  }

  async function toggleStarSegment(segId) {
    const key = String(segId);
    const seg = state.segments.get(key);
    if (!seg) return;
    const nextStarred = !Boolean(seg.starred);
    try {
      let res = null;
      try {
        res = await apiFetch("/api/live/star", {
          method: "POST",
          body: { id: Number(seg.id), starred: nextStarred },
        });
      } catch (err) {
        if (err && err.status === 404) {
          res = await apiFetch("/api/live/segments/" + encodeURIComponent(key), {
            method: "POST",
            body: { starred: nextStarred },
          });
        } else {
          throw err;
        }
      }
      const updated = (res && res.segment) || Object.assign({}, seg, { starred: nextStarred });
      upsertSubtitleSegment(updated, true);
    } catch (err) {
      // Optimistic local fallback so UX never feels dead if backend lacks endpoint
      const updated = Object.assign({}, seg, { starred: nextStarred });
      upsertSubtitleSegment(updated, true);
      showSnackbar("标星同步提示: " + err.message);
    }
  }

  async function saveInlineEdit(segId, newZh) {
    const key = String(segId);
    const seg = state.segments.get(key);
    state.editingSegId = null;
    if (!seg) return;

    const trimmed = String(newZh || "").trim();
    if (!trimmed || trimmed === (seg.zh || "").trim()) {
      upsertSubtitleSegment(seg, true);
      return;
    }

    try {
      let res = null;
      try {
        res = await apiFetch("/api/live/edit", {
          method: "POST",
          body: { id: Number(seg.id), zh: trimmed },
        });
      } catch (err) {
        if (err && err.status === 404) {
          res = await apiFetch("/api/live/segments/" + encodeURIComponent(key), {
            method: "POST",
            body: { zh: trimmed },
          });
        } else {
          throw err;
        }
      }
      const updated = (res && res.segment) || Object.assign({}, seg, { zh: trimmed, edited: true });
      upsertSubtitleSegment(updated, true);
      showSnackbar("已保存字幕校对");
    } catch (err) {
      const updated = Object.assign({}, seg, { zh: trimmed, edited: true });
      upsertSubtitleSegment(updated, true);
      showSnackbar("已本地更新: " + err.message);
    }
  }

  function startInlineEdit(segId) {
    const key = String(segId);
    const seg = state.segments.get(key);
    if (!seg || seg.is_final === false) return;
    state.editingSegId = key;
    upsertSubtitleSegment(seg, true);
    const input = dom.liveFeed.querySelector('[data-seg-id="' + key + '"] .cue-edit-input');
    if (input) {
      input.focus();
      input.select();
    }
  }

  function buildSubtitleRowElement(seg) {
    const key = String(seg.id);
    const isDraft = seg.is_final === false;
    const isStarred = Boolean(seg.starred);
    const isEditing = state.editingSegId === key && !isDraft;

    const row = document.createElement("div");
    row.className =
      "sub-item" +
      (isDraft ? " is-draft" : "") +
      (isStarred ? " is-starred" : "");
    row.dataset.segId = key;

    const timeEl = document.createElement("div");
    timeEl.className = "sub-time";
    timeEl.textContent = formatTimeMs(seg.start_ms);

    const bodyEl = document.createElement("div");
    bodyEl.className = "sub-body";

    let zhDisplay = (seg.zh || "").trim() || (seg.en || "").trim();
    if (isEditing) {
      const editWrap = document.createElement("div");
      editWrap.className = "cue-edit-wrap";

      const input = document.createElement("input");
      input.type = "text";
      input.className = "cue-edit-input";
      input.value = seg.zh || seg.en || "";
      input.setAttribute("data-testid", "cue-edit-input");
      input.setAttribute("aria-label", "编辑中文字幕");
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter") {
          e.preventDefault();
          saveInlineEdit(seg.id, input.value);
        } else if (e.key === "Escape") {
          e.preventDefault();
          state.editingSegId = null;
          upsertSubtitleSegment(seg, true);
        }
      });

      const editActions = document.createElement("div");
      editActions.className = "cue-edit-actions";

      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn btn-primary btn-xs";
      saveBtn.textContent = "保存";
      saveBtn.addEventListener("click", function () {
        saveInlineEdit(seg.id, input.value);
      });

      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn btn-text btn-xs";
      cancelBtn.textContent = "取消";
      cancelBtn.addEventListener("click", function () {
        state.editingSegId = null;
        upsertSubtitleSegment(seg, true);
      });

      editActions.appendChild(saveBtn);
      editActions.appendChild(cancelBtn);
      editWrap.appendChild(input);
      editWrap.appendChild(editActions);
      bodyEl.appendChild(editWrap);
    } else {
      const zhEl = document.createElement("div");
      zhEl.className = "sub-zh";
      zhEl.textContent = zhDisplay;
      if (!isDraft) {
        const providerHint = seg.translation_provider || seg.provider || "";
        zhEl.title = seg.refined
          ? "双击快速校对译文 · 上下文已润色" + (providerHint ? " (" + providerHint + ")" : "")
          : "双击快速校对译文";
        zhEl.addEventListener("dblclick", function () {
          startInlineEdit(seg.id);
        });
      }

      if (isDraft) {
        const tag = document.createElement("span");
        tag.className = "sub-meta-tag";
        tag.textContent = seg.is_draft_only ? "听写中" : "识别中";
        zhEl.appendChild(tag);
      } else if (seg.translating && !(seg.zh || "").trim()) {
        const tag = document.createElement("span");
        tag.className = "sub-meta-tag";
        tag.textContent = "翻译中";
        zhEl.appendChild(tag);
      } else if (seg.edited) {
        const tag = document.createElement("span");
        tag.className = "sub-meta-tag is-edited";
        tag.textContent = "已校对";
        zhEl.appendChild(tag);
      } else if (seg.refined) {
        const tag = document.createElement("span");
        tag.className = "sub-meta-tag is-refined";
        tag.setAttribute("data-testid", "cue-refined-tag");
        tag.textContent = "已润色";
        zhEl.appendChild(tag);
      }

      bodyEl.appendChild(zhEl);
    }

    const enText = (seg.en || "").trim();
    const showEn = enText && enText !== zhDisplay;
    if (showEn) {
      const enEl = document.createElement("div");
      enEl.className = "sub-en";
      enEl.textContent = enText;
      bodyEl.appendChild(enEl);
    }

    // Hover actions: Star highlight + Copy single cue
    const actionsEl = document.createElement("div");
    actionsEl.className = "sub-actions";

    if (!isDraft) {
      const starBtn = document.createElement("button");
      starBtn.type = "button";
      starBtn.className = "cue-action-btn" + (isStarred ? " is-starred" : "");
      starBtn.title = isStarred ? "取消星标重点" : "标星重点";
      starBtn.setAttribute("aria-label", starBtn.title);
      starBtn.setAttribute("aria-pressed", String(isStarred));
      starBtn.setAttribute("data-testid", "cue-star-btn");
      starBtn.appendChild(
        createSvgIcon(
          isStarred
            ? "M12 17.27 18.18 21l-1.64-7.03L22 9.24l-7.19-.61L12 2 9.19 8.63 2 9.24l5.46 4.73L5.82 21z"
            : "M22 9.24l-7.19-.62L12 2 9.19 8.63 2 9.24l5.46 4.73L5.82 21 12 17.27 18.18 21l-1.63-7.03L22 9.24zM12 15.4l-3.76 2.27 1-4.28-3.32-2.88 4.38-.38L12 6.1l1.71 4.04 4.38.38-3.32 2.88 1 4.28L12 15.4z",
          16
        )
      );
      starBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        toggleStarSegment(seg.id);
      });
      actionsEl.appendChild(starBtn);

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "cue-action-btn";
      copyBtn.title = "复制单句";
      copyBtn.setAttribute("aria-label", "复制单句");
      copyBtn.setAttribute("data-testid", "cue-copy-btn");
      copyBtn.appendChild(
        createSvgIcon(
          "M16 1H4a2 2 0 0 0-2 2v14h2V3h12V1zm3 4H8a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2zm0 16H8V7h11v14z",
          15
        )
      );
      copyBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        const parts = [];
        if (seg.zh) parts.push(seg.zh);
        if (seg.en && seg.en !== seg.zh) parts.push(seg.en);
        copyPlainText(parts.join("\n")).then(function () {
          showSnackbar("已复制该句字幕");
        });
      });
      actionsEl.appendChild(copyBtn);
    }

    row.appendChild(timeEl);
    row.appendChild(bodyEl);
    row.appendChild(actionsEl);
    return row;
  }

  function pruneDraftSegmentsUI(exceptKey) {
    let removed = false;
    const keptOrder = [];
    for (let i = 0; i < state.segmentOrder.length; i += 1) {
      const key = state.segmentOrder[i];
      const seg = state.segments.get(key);
      const isDraft = !seg || seg.is_final === false || seg.is_draft_only === true;
      if (isDraft && key !== exceptKey) {
        state.segments.delete(key);
        const el = dom.liveFeed.querySelector('[data-seg-id="' + key + '"]');
        if (el) el.remove();
        if (state.editingSegId === key) state.editingSegId = null;
        removed = true;
      } else {
        keptOrder.push(key);
      }
    }
    if (removed) {
      state.segmentOrder = keptOrder;
      updateSegmentMetaUI();
    }
  }

  function upsertSubtitleSegment(seg, skipAutoScroll) {
    if (!seg || seg.id === undefined || seg.id === null) return;
    const key = String(seg.id);
    const incomingIsDraft = seg.is_final === false || seg.is_draft_only === true;

    // Never leave orphaned older draft rows behind when a newer draft or finalized cue lands
    pruneDraftSegmentsUI(incomingIsDraft ? key : null);

    const exists = state.segments.has(key);
    const prev = state.segments.get(key) || {};
    const wasRefined = Boolean(prev.refined);
    const merged = Object.assign({}, prev, seg);
    if (!incomingIsDraft) {
      merged.is_final = true;
      merged.is_draft_only = false;
    }
    const newlyRefined = Boolean(merged.refined) && !wasRefined && exists && !merged.edited;
    state.segments.set(key, merged);

    // Update live telemetry from finalized subtitle events
    if (typeof merged.latency_ms === "number" && merged.latency_ms > 0) {
      state.lastLatencyMs = merged.latency_ms;
      const dev = String(merged.device || "").toLowerCase();
      if (dev === "cuda" || dev === "cpu") {
        state.activeDevice = dev;
      }
      renderPerfPill();
    }

    const newNode = buildSubtitleRowElement(merged);
    if (!segmentMatchesFilters(merged)) {
      newNode.classList.add("hidden");
    }

    const existingEl = dom.liveFeed.querySelector('[data-seg-id="' + key + '"]');
    if (existingEl) {
      newNode.classList.add("no-enter-anim");
      if (newlyRefined) {
        newNode.classList.add("is-just-refined");
      }
      existingEl.replaceWith(newNode);
    } else {
      if (!exists) {
        state.segmentOrder.push(key);
      }
      dom.liveFeed.appendChild(newNode);
    }

    updateSegmentMetaUI();

    if (!skipAutoScroll && state.autoScroll) {
      dom.liveFeed.scrollTop = dom.liveFeed.scrollHeight;
      dom.scrollBottomPill.classList.add("hidden");
    }
  }

  function clearSubtitleFeedUI() {
    state.segments.clear();
    state.segmentOrder = [];
    state.editingSegId = null;
    const items = dom.liveFeed.querySelectorAll(".sub-item");
    for (let i = 0; i < items.length; i += 1) {
      items[i].remove();
    }
    dom.liveExportBanner.classList.add("hidden");
    dom.scrollBottomPill.classList.add("hidden");
    updateSegmentMetaUI();
  }

  function setAutoScrollState(enabled, scrollNow) {
    state.autoScroll = Boolean(enabled);
    dom.autoscrollBtn.setAttribute("aria-pressed", String(state.autoScroll));
    dom.autoscrollBtn.textContent = state.autoScroll ? "自动滚动: 开" : "自动滚动: 关";
    if (state.autoScroll && scrollNow) {
      dom.liveFeed.scrollTo({ top: dom.liveFeed.scrollHeight, behavior: "smooth" });
      dom.scrollBottomPill.classList.add("hidden");
    }
  }

  // ---------- Models, Translation Presets, Style & Local AI Helpers ----------
  function isLocalhostUrl(rawUrl) {
    const cleaned = String(rawUrl || "").trim();
    if (!cleaned) return false;
    return /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:\/|$)/i.test(cleaned);
  }

  function inferPresetId(mode, apiBase, apiModel) {
    const m = String(mode || "free").trim().toLowerCase();
    if (m === "free" || m === "passthrough") return "free";
    if (m === "ollama") return "ollama";
    const base = String(apiBase || "").trim().toLowerCase();
    const model = String(apiModel || "").trim().toLowerCase();
    if (base.indexOf("127.0.0.1:18181") !== -1 || base.indexOf("localhost:18181") !== -1 || model.indexOf("hy-mt") !== -1) {
      return "local_mt";
    }
    if (base.indexOf("deepseek.com") !== -1) return "deepseek";
    if (base.indexOf("siliconflow") !== -1) return "siliconflow";
    if (base.indexOf("dashscope") !== -1) {
      return model.indexOf("qwen-mt") === 0 ? "qwen_mt" : "qwen";
    }
    if (base.indexOf("generativelanguage.googleapis.com") !== -1) return "gemini";
    if (base.indexOf("api.groq.com") !== -1) return "groq";
    if (base.indexOf("openrouter.ai") !== -1) return "openrouter";
    if (base.indexOf("api.openai.com") !== -1) return "openai";
    return "custom";
  }

  function updateTranslationFormVisibility() {
    const mode = state.drawerTranslatorMode || dom.translatorSelect.value || "free";
    const preset = state.drawerTranslatorPreset || inferPresetId(mode, dom.setApiBase.value, dom.setApiModel.value);
    const apiBase = (dom.setApiBase && dom.setApiBase.value) || "";
    const isLocalEndpoint = preset === "local_mt" || isLocalhostUrl(apiBase);

    if (dom.openaiFieldsGroup) {
      dom.openaiFieldsGroup.classList.toggle("hidden", mode !== "openai");
    }
    if (dom.ollamaFieldsGroup) {
      dom.ollamaFieldsGroup.classList.toggle("hidden", mode !== "ollama");
    }

    const needsKey = mode === "openai" && !isLocalEndpoint;
    if (dom.apiKeyField) {
      dom.apiKeyField.classList.toggle("hidden", !needsKey);
    }

    if (dom.noKeyBanner && dom.noKeyBannerText) {
      dom.noKeyBanner.classList.toggle("hidden", needsKey);
      if (!needsKey) {
        if (mode === "free") {
          dom.noKeyBannerText.textContent = "免配置增强直译模式：无需 API Key，已内置术语保护与口语标点清理。";
        } else if (mode === "passthrough") {
          dom.noKeyBannerText.textContent = "仅输出英文字幕，不发起任何翻译网络请求。";
        } else if (mode === "ollama") {
          dom.noKeyBannerText.textContent = "本地 Ollama 离线推理，无需 API Key，支持 Qwen3 / HY-MT 等模型。";
        } else {
          dom.noKeyBannerText.textContent = "本机 OpenAI 兼容服务（无需 API Key），支持本地 HY-MT1.5 / LM Studio / llama-server。";
        }
      }
    }
  }

  function setDrawerTranslationStyleUI(styleKey) {
    const key = state.stylesMap[styleKey] ? styleKey : "colloquial";
    state.drawerTranslationStyle = key;
    if (dom.setTranslationStyle) {
      const btns = dom.setTranslationStyle.querySelectorAll(".seg-opt");
      for (let i = 0; i < btns.length; i += 1) {
        btns[i].classList.toggle("is-active", btns[i].dataset.style === key);
      }
    }
    if (dom.translationStyleHint && state.stylesMap[key]) {
      dom.translationStyleHint.textContent = state.stylesMap[key].hint || state.stylesMap[key].description || "";
    }
  }

  function renderSelectedModelInfo() {
    const selectedId = dom.setAsrModel.value || state.settings.asr_model || "base.en";
    const meta = state.modelsMap[selectedId] || DEFAULT_MODEL_META[selectedId];
    if (!meta) return;

    dom.modelSizeBadge.textContent = meta.size_hint || (meta.size_mb ? "~" + meta.size_mb + " MB" : "标准");
    dom.modelSpeedBadge.textContent = meta.speed_badge || "流畅";
    dom.modelQualityBadge.textContent = meta.quality_badge || "均衡";

    const isCached = Boolean(meta.cached || meta.downloaded);
    dom.modelCacheBadge.textContent = isCached ? "已缓存" : "首次自动下载";
    dom.modelCacheBadge.classList.toggle("is-cached", isCached);
  }

  function highlightActivePreset() {
    const mode = state.drawerTranslatorMode || dom.translatorSelect.value || "free";
    let activeKey = state.drawerTranslatorPreset;
    if (!activeKey || !state.presetsMap[activeKey]) {
      activeKey = inferPresetId(mode, dom.setApiBase.value, dom.setApiModel.value);
    } else if (activeKey !== "custom") {
      const p = state.presetsMap[activeKey];
      if (p && p.translator_mode && p.translator_mode !== mode) {
        activeKey = inferPresetId(mode, dom.setApiBase.value, dom.setApiModel.value);
      }
    }
    state.drawerTranslatorPreset = activeKey;
    const btns = dom.presetPills.querySelectorAll(".preset-pill");
    for (let i = 0; i < btns.length; i += 1) {
      btns[i].classList.toggle("is-active", btns[i].dataset.preset === activeKey);
    }
    updateTranslationFormVisibility();
  }

  function applyTranslationPreset(presetKey) {
    const preset = state.presetsMap[presetKey] || DEFAULT_PRESETS[presetKey];
    if (!preset) return;
    state.drawerTranslatorPreset = presetKey;
    state.drawerTranslatorMode = preset.translator_mode || preset.mode || "free";
    const baseVal = preset.api_base !== undefined ? preset.api_base : preset.api_base_url;
    const modelVal = preset.api_model !== undefined ? preset.api_model : preset.model;
    if (presetKey !== "custom") {
      if (baseVal) dom.setApiBase.value = baseVal;
      if (modelVal) dom.setApiModel.value = modelVal;
      if (preset.ollama_base) dom.setOllamaBase.value = preset.ollama_base;
      if (preset.ollama_model) dom.setOllamaModel.value = preset.ollama_model;
    }
    if (dom.translatorTestResult) {
      dom.translatorTestResult.classList.add("hidden");
    }
    highlightActivePreset();
  }

  async function loadPresets() {
    try {
      const data = await apiFetch("/api/translator/presets");
      if (Array.isArray(data.presets)) {
        for (let i = 0; i < data.presets.length; i += 1) {
          const p = data.presets[i];
          if (p && p.id) {
            state.presetsMap[p.id] = Object.assign({}, DEFAULT_PRESETS[p.id] || {}, p);
          }
        }
      }
      if (Array.isArray(data.styles)) {
        for (let j = 0; j < data.styles.length; j += 1) {
          const st = data.styles[j];
          if (st && st.id) {
            state.stylesMap[st.id] = Object.assign({}, STYLE_META[st.id] || {}, st, {
              hint: st.description || st.hint || (STYLE_META[st.id] ? STYLE_META[st.id].hint : ""),
            });
          }
        }
      }
      setDrawerTranslationStyleUI(state.drawerTranslationStyle);
    } catch (_err) {
      // Built-in defaults stay active gracefully
    }
  }

  // ---------- Live Translator Connection Test ----------
  function renderTestResult(res) {
    if (!dom.translatorTestResult) return;
    dom.translatorTestResult.classList.remove("hidden", "is-ok", "is-err");
    if (res && res.ok) {
      dom.translatorTestResult.classList.add("is-ok");
      const latency = res.latency_ms !== undefined ? res.latency_ms : res.elapsed_ms;
      const msStr = typeof latency === "number" ? String(Math.round(latency)) + "ms" : "";
      const providerStr = res.provider || state.drawerTranslatorMode || "free";
      dom.testResultBadge.textContent = res.fallback_used ? "已回退免配置" : "连接成功";
      const metaParts = [providerStr];
      if (res.model && res.model !== providerStr) metaParts.push(res.model);
      if (msStr) metaParts.push(msStr);
      dom.testResultMeta.textContent = metaParts.join(" · ");
      dom.testResultZh.textContent = res.zh || "(空译文)";
      dom.testResultEn.textContent = res.en ? "原文: " + res.en : "";
    } else {
      dom.translatorTestResult.classList.add("is-err");
      dom.testResultBadge.textContent = "连接失败";
      const latency = res && (res.latency_ms !== undefined ? res.latency_ms : res.elapsed_ms);
      dom.testResultMeta.textContent = typeof latency === "number" ? String(Math.round(latency)) + "ms" : "";
      dom.testResultZh.textContent = (res && res.error) || "翻译引擎无响应，请检查地址、模型名或 API Key";
      dom.testResultEn.textContent = "";
    }
  }

  async function testTranslatorConnection() {
    if (!dom.testTranslatorBtn) return;
    dom.testTranslatorBtn.disabled = true;
    if (dom.testTranslatorLabel) dom.testTranslatorLabel.textContent = "测试中…";

    const mode = state.drawerTranslatorMode || dom.translatorSelect.value || "free";
    const apiBase = dom.setApiBase.value.trim();
    const apiModel = dom.setApiModel.value.trim();
    const ollamaBase = dom.setOllamaBase.value.trim();
    const ollamaModel = dom.setOllamaModel.value.trim();
    const modelForMode = mode === "ollama" ? ollamaModel : apiModel;
    const baseForMode = mode === "ollama" ? ollamaBase : apiBase;

    const body = {
      translator_mode: mode,
      translator_preset: state.drawerTranslatorPreset,
      api_base: apiBase,
      api_base_url: baseForMode,
      api_model: apiModel,
      model: modelForMode,
      ollama_base: ollamaBase,
      ollama_model: ollamaModel,
      translation_style: state.drawerTranslationStyle,
      fallback_to_free: dom.setFallbackToFree ? Boolean(dom.setFallbackToFree.checked) : true,
      subtitle_punctuation:
        dom.setSubtitlePunctuation && !dom.setSubtitlePunctuation.checked ? "standard" : "clean",
      glossary: dom.setGlossary ? dom.setGlossary.value : "",
    };
    const rawKey = dom.setApiKey ? dom.setApiKey.value.trim() : "";
    if (rawKey && rawKey.indexOf("••••") === -1 && rawKey !== "****") {
      body.api_key = rawKey;
    }

    try {
      const resp = await fetch("/api/translator/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      let data = null;
      try {
        data = await resp.json();
      } catch (_e) {
        data = { ok: false, error: "测试接口响应解析失败 (" + resp.status + ")" };
      }
      renderTestResult(data);
    } catch (err) {
      renderTestResult({ ok: false, error: err.message || "网络异常" });
    } finally {
      dom.testTranslatorBtn.disabled = false;
      if (dom.testTranslatorLabel) dom.testTranslatorLabel.textContent = "测试连接";
    }
  }

  // ---------- Local AI Auto-Discovery & Managed HY-MT1.5 Controls ----------
  function stopLocalMtPolling() {
    if (state.localMtPollTimer) {
      window.clearInterval(state.localMtPollTimer);
      state.localMtPollTimer = null;
    }
  }

  function ensureLocalMtPolling() {
    if (state.localMtPollTimer) return;
    state.localMtPollTimer = window.setInterval(function () {
      if (!state.localMt.downloading) {
        stopLocalMtPolling();
        return;
      }
      loadLocalMtStatus();
    }, 1200);
  }

  function applyLocalMtStatus(data) {
    if (!data || typeof data !== "object") return;
    Object.assign(state.localMt, data);
    if (typeof data.percent === "number" && data.progress === undefined) {
      state.localMt.progress = data.percent;
    }
    if (state.localMt.downloading) {
      ensureLocalMtPolling();
    } else {
      stopLocalMtPolling();
    }
    renderLocalMtCard();
  }

  function renderLocalMtCard() {
    if (!dom.localAiCard) return;
    const lm = state.localMt;
    const isDownloading = Boolean(lm.downloading);
    const isRunning = Boolean(lm.running);
    const isInstalled = Boolean(lm.installed);

    if (dom.localMtStatusBadge) {
      dom.localMtStatusBadge.classList.remove("is-running", "is-installed");
      if (isDownloading) {
        dom.localMtStatusBadge.textContent = "部署中";
      } else if (isRunning) {
        dom.localMtStatusBadge.textContent = "运行中 · " + (lm.gpu_backend || "本地").toUpperCase();
        dom.localMtStatusBadge.classList.add("is-running");
      } else if (isInstalled) {
        dom.localMtStatusBadge.textContent = "已部署 (待机)";
        dom.localMtStatusBadge.classList.add("is-installed");
      } else {
        dom.localMtStatusBadge.textContent = "未部署";
      }
    }

    if (dom.localMtStatusDesc) {
      if (lm.error && !isDownloading && !isRunning) {
        dom.localMtStatusDesc.textContent = "本地 HY-MT1.5 提示：" + lm.error;
      } else if (isRunning) {
        dom.localMtStatusDesc.textContent =
          "本地 " + (lm.model_name || "HY-MT1.5-1.8B") + " 已就绪（" + (lm.base_url || "http://127.0.0.1:18181/v1") + "），零外网延迟、零 API 费用。";
      } else if (isInstalled) {
        dom.localMtStatusDesc.textContent =
          "已缓存 " + (lm.model_name || "HY-MT1.5-1.8B") + "（~" + String(lm.size_gb || 1.13) + " GB），点击即可启动本地加速翻译。";
      } else {
        dom.localMtStatusDesc.textContent =
          "可自动发现本机 Ollama / LM Studio / llama-server，或按需一键部署腾讯 HY-MT1.5-1.8B（~1.1 GB，Vulkan 显卡加速，离线媲美云端）。";
      }
    }

    if (dom.localMtInstallBtn) {
      if (isDownloading) {
        dom.localMtInstallBtn.disabled = true;
        dom.localMtInstallBtn.textContent = "正在部署本地 HY-MT1.5…";
      } else if (isRunning) {
        dom.localMtInstallBtn.disabled = false;
        dom.localMtInstallBtn.textContent = "切换使用本地 HY-MT1.5";
      } else if (isInstalled) {
        dom.localMtInstallBtn.disabled = false;
        dom.localMtInstallBtn.textContent = "启动本地 HY-MT1.5";
      } else {
        dom.localMtInstallBtn.disabled = false;
        dom.localMtInstallBtn.textContent = "一键部署本地 HY-MT1.5 (1.1GB)";
      }
    }

    if (dom.localMtStopBtn) {
      dom.localMtStopBtn.classList.toggle("hidden", !isRunning);
      dom.localMtStopBtn.disabled = isDownloading;
    }

    if (dom.localMtProgressWrap) {
      dom.localMtProgressWrap.classList.toggle("hidden", !isDownloading);
      if (isDownloading) {
        const rawPct = Number(lm.progress) || 0;
        const pct = rawPct <= 1 && rawPct > 0 ? Math.round(rawPct * 100) : Math.max(0, Math.min(100, Math.round(rawPct)));
        dom.localMtProgressPct.textContent = String(pct) + "%";
        dom.localMtProgressFill.style.width = String(pct) + "%";
        dom.localMtProgressText.textContent = lm.message || lm.stage || "正在下载并启动本地 HY-MT1.5…";
      }
    }
  }

  async function loadLocalMtStatus() {
    try {
      const data = await apiFetch("/api/translator/local-mt/status");
      applyLocalMtStatus(data);
    } catch (_err) {
      renderLocalMtCard();
    }
  }

  function renderDetectedLocalServers(servers) {
    if (!dom.localServersList) return;
    while (dom.localServersList.firstChild) {
      dom.localServersList.removeChild(dom.localServersList.firstChild);
    }

    if (!Array.isArray(servers) || servers.length === 0) {
      dom.localServersList.classList.remove("hidden");
      const empty = document.createElement("div");
      empty.className = "field-hint";
      empty.textContent = "未发现运行中的 Ollama / LM Studio / llama-server；可点击下方一键部署内置 HY-MT1.5。";
      dom.localServersList.appendChild(empty);
      return;
    }

    dom.localServersList.classList.remove("hidden");
    for (let i = 0; i < servers.length; i += 1) {
      const srv = servers[i];
      const group = document.createElement("div");
      group.className = "local-server-group";

      const hdr = document.createElement("div");
      hdr.className = "local-server-header";
      const titleSpan = document.createElement("span");
      titleSpan.textContent = (srv.label || srv.kind || "本地服务") + " · " + (srv.base_url || "");
      const latSpan = document.createElement("span");
      latSpan.className = "local-server-latency";
      latSpan.textContent = typeof srv.latency_ms === "number" ? String(Math.round(srv.latency_ms)) + "ms" : "在线";
      hdr.appendChild(titleSpan);
      hdr.appendChild(latSpan);
      group.appendChild(hdr);

      const chipsWrap = document.createElement("div");
      chipsWrap.className = "local-model-chips";
      const models = Array.isArray(srv.models) && srv.models.length > 0
        ? srv.models
        : (srv.recommended_model ? [srv.recommended_model] : []);

      if (models.length === 0) {
        const note = document.createElement("span");
        note.className = "field-hint";
        note.textContent = "服务已启动但暂无已加载模型";
        chipsWrap.appendChild(note);
      } else {
        for (let m = 0; m < models.length; m += 1) {
          const modelName = String(models[m]);
          const chip = document.createElement("button");
          chip.type = "button";
          chip.className =
            "local-model-chip" + (modelName === srv.recommended_model ? " is-recommended" : "");
          chip.textContent = modelName;
          chip.setAttribute("data-testid", "local-model-chip");
          chip.addEventListener("click", (function (serverObj, chosenModel) {
            return function () {
              const targetMode = serverObj.mode === "ollama" ? "ollama" : "openai";
              state.drawerTranslatorMode = targetMode;
              if (targetMode === "ollama") {
                state.drawerTranslatorPreset = "ollama";
                dom.setOllamaBase.value = serverObj.base_url || "http://127.0.0.1:11434";
                dom.setOllamaModel.value = chosenModel;
              } else {
                state.drawerTranslatorPreset =
                  inferPresetId("openai", serverObj.base_url, chosenModel) || "custom";
                dom.setApiBase.value = serverObj.base_url || "http://127.0.0.1:18181/v1";
                dom.setApiModel.value = chosenModel;
              }
              highlightActivePreset();
              showSnackbar("已选用本地模型: " + chosenModel);
            };
          })(srv, modelName));
          chipsWrap.appendChild(chip);
        }
      }
      group.appendChild(chipsWrap);
      dom.localServersList.appendChild(group);
    }
  }

  async function detectLocalAiServers() {
    if (!dom.detectLocalBtn) return;
    dom.detectLocalBtn.disabled = true;
    dom.detectLocalBtn.textContent = "扫描中…";
    try {
      const data = await apiFetch("/api/translator/detect-local");
      const servers = Array.isArray(data.servers) ? data.servers : [];
      state.detectedLocalServers = servers;
      renderDetectedLocalServers(servers);
      if (data.managed_local_mt) {
        applyLocalMtStatus(data.managed_local_mt);
      }
      showSnackbar(servers.length > 0 ? "发现 " + servers.length + " 个本地 AI 服务" : "未检测到运行中的本地 AI 服务");
    } catch (err) {
      showSnackbar("扫描本地服务失败: " + err.message);
    } finally {
      dom.detectLocalBtn.disabled = false;
      dom.detectLocalBtn.textContent = "扫描本地 AI";
    }
  }

  async function installOrUseLocalMt() {
    if (state.localMt.downloading) return;
    if (state.localMt.running) {
      applyTranslationPreset("local_mt");
      if (state.localMt.base_url) dom.setApiBase.value = state.localMt.base_url;
      if (state.localMt.model_id) dom.setApiModel.value = state.localMt.model_id;
      highlightActivePreset();
      showSnackbar("已切换至本地 HY-MT1.5，点击「保存设置」即可生效");
      return;
    }

    if (dom.localMtInstallBtn) dom.localMtInstallBtn.disabled = true;
    applyLocalMtStatus({ downloading: true, progress: 0.02, stage: "正在准备下载并启动本地 HY-MT1.5…", error: "" });
    try {
      const res = await apiFetch("/api/translator/local-mt/install", {
        method: "POST",
        body: {},
      });
      if (res && res.status) {
        applyLocalMtStatus(res.status);
      }
      if (state.localMt.running) {
        applyTranslationPreset("local_mt");
        showSnackbar("本地 HY-MT1.5 翻译引擎已就绪");
      } else {
        showSnackbar("已开始后台部署本地 HY-MT1.5 引擎");
      }
    } catch (err) {
      applyLocalMtStatus({ downloading: false, error: err.message || "部署失败" });
      showSnackbar("本地 HY-MT1.5 部署失败: " + err.message);
    }
  }

  async function stopLocalMt() {
    if (!dom.localMtStopBtn) return;
    dom.localMtStopBtn.disabled = true;
    try {
      const res = await apiFetch("/api/translator/local-mt/stop", {
        method: "POST",
        body: {},
      });
      if (res && res.status) {
        applyLocalMtStatus(res.status);
      } else {
        applyLocalMtStatus({ running: false, downloading: false });
      }
      showSnackbar("已停止本地 HY-MT1.5 并释放显存");
      loadRuntimeStatus();
    } catch (err) {
      showSnackbar("停止本地引擎失败: " + err.message);
    } finally {
      renderLocalMtCard();
    }
  }

  async function retranslateAllSubtitles() {
    if (state.retranslatingAll || state.segmentOrder.length === 0) return;
    state.retranslatingAll = true;
    if (dom.retranslateAllBtn) dom.retranslateAllBtn.disabled = true;
    if (dom.retranslateAllLabel) dom.retranslateAllLabel.textContent = "润色中…";
    try {
      const res = await apiFetch("/api/live/retranslate", {
        method: "POST",
        body: { only_unrefined: false },
      });
      const updated = Number(res.updated) || 0;
      const skipped = Number(res.skipped_edited) || 0;
      const skipNote = skipped > 0 ? "，保留 " + String(skipped) + " 句手动校对" : "";
      showSnackbar("上下文润色完成：更新 " + String(updated) + " 句" + skipNote);
    } catch (err) {
      showSnackbar("批量润色失败: " + err.message);
    } finally {
      state.retranslatingAll = false;
      if (dom.retranslateAllBtn) dom.retranslateAllBtn.disabled = false;
      if (dom.retranslateAllLabel) dom.retranslateAllLabel.textContent = "润色全部字幕";
    }
  }

  async function loadModels() {
    try {
      const data = await apiFetch("/api/models");
      const list = Array.isArray(data.models) ? data.models : [];
      if (list.length > 0) {
        const currentVal = dom.setAsrModel.value || state.settings.asr_model || "base.en";
        while (dom.setAsrModel.firstChild) {
          dom.setAsrModel.removeChild(dom.setAsrModel.firstChild);
        }
        for (let i = 0; i < list.length; i += 1) {
          const item = list[i];
          const id = item.id || item.name;
          if (!id) continue;
          const cached = Boolean(item.cached || item.downloaded);
          const mergedMeta = Object.assign({}, DEFAULT_MODEL_META[id] || {}, item, {
            id: id,
            cached: cached,
          });
          state.modelsMap[id] = mergedMeta;

          const opt = document.createElement("option");
          opt.value = id;
          const baseName = item.name || item.label || id;
          const badge = cached ? " [已缓存]" : item.recommended ? " [推荐]" : "";
          opt.textContent = baseName + badge;
          dom.setAsrModel.appendChild(opt);
        }
        if (state.modelsMap[currentVal]) {
          dom.setAsrModel.value = currentVal;
        }
      }

      if (Array.isArray(data.provider_presets)) {
        for (let j = 0; j < data.provider_presets.length; j += 1) {
          const p = data.provider_presets[j];
          if (p && p.id) {
            state.presetsMap[p.id] = p;
          }
        }
      }
    } catch (_err) {
      // Fallback to built-in model list on older servers
    }
    renderSelectedModelInfo();
  }

  // ---------- Server Hydration & SSE ----------
  async function loadHealth() {
    try {
      const data = await apiFetch("/api/health");
      state.demoAvailable = Boolean(data.demo_available);
      state.demoMediaPath = data.demo_media_path || "";
      state.gpuAvailable = Boolean(data.gpu_available);
      state.gpuName = data.gpu_name || "";
      state.cudaReady = Boolean(data.cuda_ready || data.cublas_available);
      if (data.asr_device_active) {
        state.activeDevice = String(data.asr_device_active).toLowerCase();
      } else if (data.active_asr_device) {
        state.activeDevice = String(data.active_asr_device).toLowerCase();
      }
      if (data.asr_device_label) {
        state.activeDeviceLabel = String(data.asr_device_label);
      }
      if (typeof data.last_latency_ms === "number" && data.last_latency_ms > 0) {
        state.lastLatencyMs = data.last_latency_ms;
      }
      if (typeof data.memory_rss_mb === "number" && data.memory_rss_mb > 0) {
        state.memoryRssMb = data.memory_rss_mb;
      }
      if (typeof data.asr_model_loaded === "boolean") {
        state.asrModelLoaded = data.asr_model_loaded;
      }
      if (typeof data.cuda_runtime_installed === "boolean") {
        state.cudaRuntimeInstalled = data.cuda_runtime_installed;
      }
      if (typeof data.cuda_runtime_source === "string") {
        state.cudaRuntimeSource = data.cuda_runtime_source;
      }
      if (typeof data.cuda_runtime_mb === "number") {
        state.cudaRuntimeMb = data.cuda_runtime_mb;
      }
      if (typeof data.cuda_status_text === "string") {
        state.cudaStatusText = data.cuda_status_text;
      }

      dom.demoLiveLabel.textContent = state.demoAvailable ? "真实演示 (3B1B)" : "离线演示";

      if (state.gpuAvailable && state.cudaReady) {
        dom.setHwHint.textContent =
          "CUDA GPU 加速已就绪: " + (state.gpuName || "NVIDIA GPU") + " (float16 高速推理)";
      } else if (state.gpuAvailable) {
        dom.setHwHint.textContent =
          "检测到 " + (state.gpuName || "NVIDIA GPU") + "（未安装 CUDA 加速包，当前为超轻量 CPU int8 推理）";
      } else {
        dom.setHwHint.textContent = "当前未启用 CUDA，将使用高速 CPU int8 推理";
      }
      renderPerfPill();
      renderRuntimeCard();
    } catch (_err) {
      dom.hwBadgeText.textContent = "Studio";
      dom.setHwHint.textContent = "本地推理服务连接中…";
    }
  }

  async function loadDevices(showToast) {
    try {
      const url = showToast ? "/api/devices?refresh=1" : "/api/devices";
      const data = await apiFetch(url);
      const devices = Array.isArray(data.devices) ? data.devices : [];
      const prevVal = dom.deviceSelect.value;

      while (dom.deviceSelect.firstChild) {
        dom.deviceSelect.removeChild(dom.deviceSelect.firstChild);
      }

      if (devices.length === 0) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = "未检测到系统音频设备（可使用真实演示）";
        dom.deviceSelect.appendChild(opt);
      } else {
        for (let i = 0; i < devices.length; i += 1) {
          const d = devices[i];
          const opt = document.createElement("option");
          opt.value = d.id;
          if (d.is_loopback) {
            opt.textContent = "系统声音 · " + d.name + (d.is_default ? " (默认 · 边看视频边翻)" : " (环回)");
          } else {
            opt.textContent = "输入设备 · " + d.name;
          }
          dom.deviceSelect.appendChild(opt);
        }

        if (prevVal && devices.some(function (d) { return d.id === prevVal; })) {
          dom.deviceSelect.value = prevVal;
        } else if (data.default_device_id) {
          dom.deviceSelect.value = data.default_device_id;
        }
      }

      if (showToast) {
        showSnackbar("已刷新音频设备 (" + devices.length + " 个)");
      }
    } catch (err) {
      if (showToast) {
        showSnackbar("刷新设备失败: " + err.message);
      }
    }
  }

  function normalizeGlossaryToText(raw) {
    if (typeof raw === "string") return raw;
    if (Array.isArray(raw)) {
      return raw
        .filter(function (item) { return item && item.en && item.zh; })
        .map(function (item) { return String(item.en) + "=" + String(item.zh); })
        .join("\n");
    }
    return "";
  }

  function setDrawerOverlayWidthUI(widthPx) {
    const num = Number(widthPx) || 900;
    const snapped = num <= 760 ? 680 : num >= 1020 ? 1120 : 900;
    state.drawerOverlayWidth = snapped;
    const btns = dom.setOverlayWidth.querySelectorAll(".seg-opt");
    for (let i = 0; i < btns.length; i += 1) {
      btns[i].classList.toggle("is-active", Number(btns[i].dataset.width) === snapped);
    }
  }

  function setDrawerOverlayLinesUI(lines) {
    const n = Number(lines);
    const norm = !Number.isFinite(n) ? 2 : n <= 1 ? 1 : n >= 3 ? 3 : 2;
    state.drawerOverlayLines = norm;
    const btns = dom.setOverlayLines.querySelectorAll(".seg-opt");
    for (let i = 0; i < btns.length; i += 1) {
      btns[i].classList.toggle("is-active", Number(btns[i].dataset.lines) === norm);
    }
  }

  function syncSettingsToUI(cfg, resetSecretInput) {
    Object.assign(state.settings, cfg || {});
    if (resetSecretInput) {
      state.clearApiKeyPending = false;
      dom.setApiKey.value = "";
    }

    if (cfg && cfg.theme) {
      applyTheme(cfg.theme, false);
    }

    state.drawerTranslatorMode = state.settings.translator_mode || "free";
    dom.translatorSelect.value = state.drawerTranslatorMode;
    if (state.settings.asr_model) {
      dom.setAsrModel.value = state.settings.asr_model;
    }
    dom.setDeviceMode.value = state.settings.device_mode || "auto";
    dom.setApiBase.value = state.settings.api_base || "https://api.openai.com/v1";
    dom.setApiModel.value = state.settings.api_model || "gpt-4o-mini";
    dom.setOllamaBase.value = state.settings.ollama_base || "http://127.0.0.1:11434";
    dom.setOllamaModel.value = state.settings.ollama_model || "qwen3:4b";

    state.drawerTranslatorPreset =
      (cfg && cfg.translator_preset && state.presetsMap[cfg.translator_preset])
        ? cfg.translator_preset
        : inferPresetId(state.drawerTranslatorMode, dom.setApiBase.value, dom.setApiModel.value);

    const styleKey = state.settings.translation_style || "colloquial";
    if (dom.styleSelect && STYLE_META[styleKey]) {
      dom.styleSelect.value = styleKey;
    }
    setDrawerTranslationStyleUI(styleKey);

    if (dom.setContextWindow && state.settings.translation_context_window !== undefined) {
      const cw = Number(state.settings.translation_context_window);
      const snappedCw = !Number.isFinite(cw) ? "5" : cw <= 0 ? "0" : cw <= 3 ? "3" : cw >= 7 ? "8" : "5";
      dom.setContextWindow.value = snappedCw;
    }
    if (dom.setTwoPassRefine) {
      dom.setTwoPassRefine.checked = state.settings.two_pass_refine !== false;
    }
    if (dom.setSubtitlePunctuation) {
      dom.setSubtitlePunctuation.checked = state.settings.subtitle_punctuation !== "standard";
    }
    if (dom.setAsrFillerCleanup) {
      dom.setAsrFillerCleanup.checked = state.settings.asr_filler_cleanup !== false;
    }
    if (dom.setFallbackToFree) {
      dom.setFallbackToFree.checked = state.settings.fallback_to_free !== false;
    }

    if (cfg && cfg.hf_mirror !== undefined) {
      const m = cfg.hf_mirror;
      dom.setHfMirror.checked = !(m === false || m === "off" || m === "false");
    }

    if (cfg && cfg.glossary !== undefined) {
      dom.setGlossary.value = normalizeGlossaryToText(cfg.glossary);
    }

    if (cfg && cfg.overlay_width !== undefined) {
      setDrawerOverlayWidthUI(cfg.overlay_width);
    }
    if (cfg && cfg.overlay_lines !== undefined) {
      setDrawerOverlayLinesUI(cfg.overlay_lines);
    }
    if (cfg && cfg.reading_pace !== undefined) {
      setDrawerReadingPaceUI(cfg.reading_pace);
      renderQuickPaceUI(cfg.reading_pace);
    } else {
      setDrawerReadingPaceUI(state.settings.reading_pace);
      renderQuickPaceUI(state.settings.reading_pace);
    }
    if (cfg && cfg.subtitle_mode !== undefined) {
      setDrawerSubtitleModeUI(cfg.subtitle_mode);
    } else {
      setDrawerSubtitleModeUI(state.settings.subtitle_mode);
    }
    if (dom.setIdleUnload && state.settings.idle_unload_s !== undefined) {
      const idleSec = Number(state.settings.idle_unload_s);
      const snappedIdle = idleSec === 0 ? "0" : idleSec >= 240 ? "300" : "120";
      dom.setIdleUnload.value = snappedIdle;
    }
    if (cfg && typeof cfg.overlay_locked === "boolean") {
      updateOverlayLockUI(cfg.overlay_locked);
    }

    if (state.settings.api_key_set && !state.clearApiKeyPending) {
      dom.setApiKey.placeholder = "已保存 (" + (state.settings.api_key_masked || "****") + ")，留空保持不变";
      dom.clearApiKeyBtn.classList.remove("hidden");
    } else if (!state.clearApiKeyPending) {
      dom.setApiKey.placeholder = "免配置直译或本地 Ollama 可留空";
      dom.clearApiKeyBtn.classList.add("hidden");
    }

    const fontSize = Number(state.settings.overlay_font_size) || 22;
    const opacityPct = Math.round((Number(state.settings.overlay_opacity) || 0.86) * 100);
    dom.setOverlaySize.value = String(fontSize);
    dom.setOverlaySizeVal.textContent = String(fontSize) + "px";
    dom.setOverlayOpacity.value = String(opacityPct);
    dom.setOverlayOpacityVal.textContent = String(opacityPct) + "%";
    dom.setShowEnglish.checked = state.settings.show_english !== false;

    if (cfg && cfg.asr_device_active) {
      state.activeDevice = String(cfg.asr_device_active).toLowerCase();
    }
    if (cfg && cfg.asr_device_label) {
      state.activeDeviceLabel = String(cfg.asr_device_label);
    }
    if (cfg && typeof cfg.last_latency_ms === "number" && cfg.last_latency_ms > 0) {
      state.lastLatencyMs = cfg.last_latency_ms;
    }

    renderSelectedModelInfo();
    highlightActivePreset();
    renderPerfPill();
  }

  async function loadSettings() {
    try {
      const data = await apiFetch("/api/settings");
      syncSettingsToUI(data, true);
    } catch (_err) {}
  }

  async function loadHistory() {
    try {
      const data = await apiFetch("/api/live/history");
      updateLiveStatusUI(data.running, data.stage, data.message, data);
      clearSubtitleFeedUI();
      const segs = Array.isArray(data.segments) ? data.segments : [];
      for (let i = 0; i < segs.length; i += 1) {
        if (!data.running && (segs[i].is_final === false || segs[i].is_draft_only === true)) {
          continue;
        }
        upsertSubtitleSegment(segs[i], true);
      }
      if (!data.running) {
        pruneDraftSegmentsUI();
      }
      if (segs.length > 0 && state.autoScroll) {
        dom.liveFeed.scrollTop = dom.liveFeed.scrollHeight;
      }
    } catch (_err) {}
  }

  function connectSSE() {
    if (state.sse) {
      try {
        state.sse.close();
      } catch (_e) {}
      state.sse = null;
    }

    const es = new EventSource("/api/live/stream");
    state.sse = es;

    es.onmessage = function (evt) {
      if (!evt.data) return;
      let payload = null;
      try {
        payload = JSON.parse(evt.data);
      } catch (_e) {
        return;
      }

      if (payload.type === "subtitle") {
        upsertSubtitleSegment(payload, false);
      } else if (payload.type === "subtitle_update") {
        upsertSubtitleSegment(payload, true);
      } else if (payload.type === "meter" || payload.type === "audio_level") {
        updateAudioMeter(payload);
      } else if (payload.type === "status") {
        updateLiveStatusUI(payload.running, payload.stage, payload.message, payload);
      } else if (payload.type === "model_progress") {
        const active = payload.stage === "downloading" || payload.stage === "loading";
        dom.modelProgressBanner.classList.toggle("hidden", !active);
        if (active && payload.message) {
          dom.modelProgressText.textContent = payload.message;
        }
        if (payload.stage === "ready") {
          loadModels();
          loadRuntimeStatus();
        }
      } else if (payload.type === "runtime_progress") {
        if (payload.task === "local_mt" || payload.target === "local_mt") {
          const st = String(payload.stage || "").toLowerCase();
          const nested = payload.status && typeof payload.status === "object" ? payload.status : null;
          const finished =
            st === "ready" ||
            st === "running" ||
            st === "error" ||
            st === "stopped" ||
            st === "idle" ||
            st === "installed";
          const isDownloading =
            nested && typeof nested.downloading === "boolean"
              ? nested.downloading
              : typeof payload.downloading === "boolean"
                ? payload.downloading
                : !finished;
          const isRunning =
            nested && typeof nested.running === "boolean"
              ? nested.running
              : typeof payload.running === "boolean"
                ? payload.running
                : st === "ready" || st === "running"
                  ? true
                  : st === "stopped" || st === "idle" || st === "error"
                    ? false
                    : state.localMt.running;
          const isInstalled =
            nested && typeof nested.installed === "boolean"
              ? nested.installed
              : typeof payload.installed === "boolean"
                ? payload.installed
                : st === "ready" || st === "running" || st === "installed"
                  ? true
                  : st === "idle"
                    ? false
                    : state.localMt.installed;
          const prog =
            typeof payload.progress === "number"
              ? payload.progress
              : typeof payload.percent === "number"
                ? payload.percent / 100
                : nested && typeof nested.progress === "number"
                  ? nested.progress
                  : state.localMt.progress;
          const patch = Object.assign({}, nested || {}, {
            downloading: isDownloading,
            running: isRunning,
            installed: isInstalled,
            progress: prog,
            stage: st,
            message: typeof payload.message === "string" ? payload.message : state.localMt.message,
            error:
              st === "error"
                ? (payload.error || payload.message || "部署失败")
                : typeof payload.error === "string"
                  ? payload.error
                  : "",
          });
          applyLocalMtStatus(patch);
          if (st === "ready" || st === "running") {
            showSnackbar(payload.message || "本地 HY-MT1.5 翻译引擎已就绪");
            loadLocalMtStatus();
          } else if (st === "error") {
            showSnackbar(payload.message || "本地 HY-MT1.5 部署失败");
            loadLocalMtStatus();
          }
        } else if (payload.task === "cuda") {
          const st = String(payload.stage || "");
          const finished = st === "ready" || st === "error" || st === "removed";
          state.cudaInstalling = !finished;
          if (typeof payload.percent === "number") state.cudaInstallPercent = payload.percent;
          if (typeof payload.message === "string") state.cudaInstallMessage = payload.message;
          if (typeof payload.cuda_ready === "boolean") state.cudaReady = payload.cuda_ready;
          if (typeof payload.cuda_runtime_mb === "number") state.cudaRuntimeMb = payload.cuda_runtime_mb;
          if (st === "ready") {
            state.cudaRuntimeInstalled = true;
            showSnackbar(payload.message || "RTX GPU 加速包安装完成");
            loadRuntimeStatus();
          } else if (st === "error") {
            showSnackbar(payload.message || "GPU 加速包下载失败");
            loadRuntimeStatus();
          } else if (st === "removed") {
            state.cudaRuntimeInstalled = false;
            loadRuntimeStatus();
          }
          renderPerfPill();
          renderRuntimeCard();
        }
      } else if (payload.type === "settings") {
        if (dom.settingsDrawer && dom.settingsDrawer.classList.contains("is-open")) {
          Object.assign(state.settings, payload || {});
          if (payload.theme) applyTheme(payload.theme, false);
          if (typeof payload.overlay_locked === "boolean") updateOverlayLockUI(payload.overlay_locked);
          if (payload.reading_pace !== undefined) renderQuickPaceUI(payload.reading_pace);
          if (payload.translation_style && dom.styleSelect && STYLE_META[payload.translation_style]) {
            dom.styleSelect.value = payload.translation_style;
          }
          renderPerfPill();
        } else {
          syncSettingsToUI(payload, false);
        }
      } else if (payload.type === "clear") {
        clearSubtitleFeedUI();
      }
    };

    es.onerror = function () {
      if (state.sse === es) {
        try {
          es.close();
        } catch (_e) {}
        state.sse = null;
      }
      if (!state.sseRetryTimer) {
        state.sseRetryTimer = window.setTimeout(function () {
          state.sseRetryTimer = null;
          connectSSE();
        }, 2000);
      }
    };
  }

  // ---------- Live Actions ----------
  async function toggleLiveTranslation() {
    if (state.liveToggling) return;
    state.liveToggling = true;
    dom.liveToggleBtn.disabled = true;
    if (dom.railFabBtn) dom.railFabBtn.disabled = true;
    try {
      if (state.running) {
        try {
          await apiFetch("/api/live/stop", { method: "POST", body: {} });
          updateLiveStatusUI(false, "idle", "已停止翻译");
        } catch (err) {
          showSnackbar("停止失败: " + err.message);
        }
        return;
      }

      try {
        const deviceId = dom.deviceSelect.value || undefined;
        const res = await apiFetch("/api/live/start", {
          method: "POST",
          body: {
            device_id: deviceId,
            source_mode: "loopback",
          },
        });
        updateLiveStatusUI(res.running, res.stage, res.message, res);
      } catch (err) {
        updateLiveStatusUI(false, "error", err.message);
        showSnackbar("无法启动实时翻译: " + err.message);
      }
    } finally {
      state.liveToggling = false;
      dom.liveToggleBtn.disabled = false;
      if (dom.railFabBtn) dom.railFabBtn.disabled = false;
    }
  }

  async function startDemoLive() {
    if (state.running) return;
    dom.demoLiveBtn.disabled = true;
    try {
      const mode = state.demoAvailable ? "demo_file" : "mock";
      const body = mode === "demo_file"
        ? { source_mode: "demo_file", pacing: "realtime" }
        : { source_mode: "mock" };
      const res = await apiFetch("/api/live/start", {
        method: "POST",
        body: body,
      });
      updateLiveStatusUI(res.running, res.stage, res.message, res);
      showSnackbar(
        mode === "demo_file"
          ? "正在运行 3B1B 英文原声实时识别与翻译…"
          : "正在运行离线双语字幕演示…"
      );
    } catch (err) {
      showSnackbar("演示启动失败: " + err.message);
      dom.demoLiveBtn.disabled = false;
    }
  }

  async function toggleOverlayWindow() {
    const nextState = !state.overlayVisible;
    if (hasPyWebView() && typeof window.pywebview.api.toggle_overlay === "function") {
      try {
        const res = await window.pywebview.api.toggle_overlay(nextState);
        if (res && typeof res.visible === "boolean") updateOverlayButtonUI(res.visible);
        if (res && typeof res.locked === "boolean") updateOverlayLockUI(res.locked);
      } catch (err) {
        showSnackbar("切换悬浮窗失败: " + err.message);
      }
      return;
    }

    // Browser preview fallback
    if (state.overlayPopup && state.overlayPopup.closed) {
      state.overlayPopup = null;
      state.overlayVisible = false;
    }
    const wantOpen = !state.overlayVisible;
    if (wantOpen) {
      const w = Number(state.settings.overlay_width) || 900;
      const lines = Number(state.settings.overlay_lines) || 2;
      const h = lines >= 3 ? 284 : lines <= 1 ? 168 : 226;
      const left = Math.max(0, Math.round((window.screen.width - w) / 2));
      const top = Math.max(0, window.screen.height - h - 90);
      const features = "width=" + w + ",height=" + h + ",left=" + left + ",top=" + top + ",noopener=no";
      const popup = window.open("/overlay", "clipatlas_overlay", features);
      if (!popup || popup.closed) {
        state.overlayPopup = null;
        updateOverlayButtonUI(false);
        showSnackbar("浏览器拦截了悬浮窗弹窗，请允许弹出窗口");
        return;
      }
      state.overlayPopup = popup;
      updateOverlayButtonUI(true);
      try {
        popup.addEventListener("beforeunload", function () {
          if (state.overlayPopup === popup) {
            state.overlayPopup = null;
            updateOverlayButtonUI(false);
          }
        });
      } catch (_e) {}
    } else {
      if (state.overlayPopup && !state.overlayPopup.closed) {
        state.overlayPopup.close();
      }
      state.overlayPopup = null;
      updateOverlayButtonUI(false);
    }
  }

  async function toggleOverlayClickThrough() {
    const nextLocked = !state.overlayLocked;
    if (hasPyWebView() && typeof window.pywebview.api.set_overlay_click_through === "function") {
      try {
        const res = await window.pywebview.api.set_overlay_click_through(nextLocked);
        updateOverlayLockUI(res && typeof res.locked === "boolean" ? res.locked : nextLocked);
        showSnackbar(state.overlayLocked ? "已锁定鼠标穿透 (Alt+Shift+L 解锁)" : "已解锁悬浮字幕窗");
      } catch (err) {
        showSnackbar("穿透锁定切换失败: " + err.message);
      }
      return;
    }

    updateOverlayLockUI(nextLocked);
    try {
      await apiFetch("/api/settings", {
        method: "POST",
        body: { overlay_locked: nextLocked },
      });
      showSnackbar(nextLocked ? "已锁定鼠标穿透 (Alt+Shift+L 解锁)" : "已解锁悬浮字幕窗");
    } catch (_err) {}
  }

  async function exportLiveToAtlas() {
    if (state.segmentOrder.length === 0) return;
    dom.exportAtlasBtn.disabled = true;
    try {
      const res = await apiFetch("/api/live/export-atlas", {
        method: "POST",
        body: {},
      });
      state.lastLiveExport = res;
      state.selectedRecentPath = res.html_path || "";
      const starNote = res.starred_count ? " · " + String(res.starred_count) + " 条重点" : "";
      dom.liveExportText.textContent =
        "已生成交互目录书 · " + String(res.cues || 0) + " 条字幕 · " + String(res.chapters || 0) + " 个章节" + starNote;
      dom.liveExportPreviewBtn.classList.remove("hidden");
      dom.liveExportBrowserBtn.classList.remove("hidden");
      dom.liveExportBanner.classList.remove("hidden");
      window.requestAnimationFrame(function () {
        dom.liveFeed.scrollTop = dom.liveFeed.scrollHeight;
      });
      loadRecentAtlases();
      showSnackbar("已保存为交互目录书");
    } catch (err) {
      showSnackbar("导出目录书失败: " + err.message);
    } finally {
      dom.exportAtlasBtn.disabled = false;
    }
  }

  async function exportLiveFile(format) {
    if (state.segmentOrder.length === 0) return;
    const isMd = format === "md";
    const btn = isMd ? dom.exportMdBtn : dom.exportSrtBtn;
    btn.disabled = true;
    try {
      let res = null;
      try {
        res = await apiFetch("/api/live/export-file", {
          method: "POST",
          body: { format: format, starred_only: state.starFilterOnly },
        });
      } catch (err) {
        if (err && err.status === 404) {
          res = await apiFetch("/api/live/export", {
            method: "POST",
            body: { format: isMd ? "markdown" : "srt", starred_only: state.starFilterOnly },
          });
        } else {
          throw err;
        }
      }
      const filePath = res.path || res.file_path || "";
      state.lastLiveExport = { html_path: filePath, preview_url: "" };
      dom.liveExportText.textContent =
        "已导出 " + (isMd ? "Markdown 笔记" : "SRT 双语字幕") + " · " + (res.filename || basename(filePath));
      dom.liveExportPreviewBtn.classList.add("hidden");
      dom.liveExportBrowserBtn.classList.add("hidden");
      dom.liveExportBanner.classList.remove("hidden");
      showSnackbar("已导出 " + (isMd ? "Markdown" : "SRT"));
    } catch (err) {
      showSnackbar("导出失败: " + err.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function copyBilingualSubtitles() {
    if (state.segmentOrder.length === 0) return;
    const lines = [];
    let copiedCount = 0;
    for (let i = 0; i < state.segmentOrder.length; i += 1) {
      const seg = state.segments.get(state.segmentOrder[i]);
      if (!seg || seg.is_final === false || seg.is_draft_only === true || !segmentMatchesFilters(seg)) {
        continue;
      }
      const ts = "[" + formatTimeMs(seg.start_ms) + "]" + (seg.starred ? " ★" : "");
      let added = false;
      if (seg.zh) {
        lines.push(ts + " " + seg.zh);
        added = true;
      }
      if (seg.en && seg.en !== seg.zh) {
        lines.push((added ? "        " : ts + " ") + seg.en);
        added = true;
      }
      if (added) copiedCount += 1;
    }
    if (copiedCount === 0) return;
    await copyPlainText(lines.join("\n"));
    showSnackbar("已复制双语字幕 (" + copiedCount + " 句)");
  }

  async function clearLiveSession() {
    try {
      await apiFetch("/api/live/clear", { method: "POST", body: {} });
      clearSubtitleFeedUI();
      showSnackbar("已清空字幕记录");
    } catch (err) {
      showSnackbar("清空失败: " + err.message);
    }
  }

  // ---------- Tab 2: Atlas Builder (Stepper + Drag & Drop) ----------
  function updateAtlasStepIndicator(stepState) {
    if (!dom.atlasSteps) return;
    const steps = dom.atlasSteps.querySelectorAll(".atlas-step");
    const hasInput = Boolean(dom.atlasInput.value.trim());
    let activeStep = 1;
    if (stepState === "done") {
      activeStep = 4;
    } else if (stepState === "building") {
      activeStep = 3;
    } else if (hasInput) {
      activeStep = 2;
    }

    for (let i = 0; i < steps.length; i += 1) {
      const num = Number(steps[i].dataset.step);
      steps[i].classList.toggle("is-done", num < activeStep);
      steps[i].classList.toggle("is-active", num === activeStep);
    }
  }

  function renderSelectedSubtitleChips() {
    while (dom.selectedSubsChips.firstChild) {
      dom.selectedSubsChips.removeChild(dom.selectedSubsChips.firstChild);
    }
    for (let i = 0; i < state.selectedSubtitlePaths.length; i += 1) {
      const pathStr = state.selectedSubtitlePaths[i];
      const chip = document.createElement("span");
      chip.className = "file-chip";

      const label = document.createElement("span");
      label.textContent = basename(pathStr);
      chip.appendChild(label);

      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.setAttribute("aria-label", "移除字幕 " + basename(pathStr));
      rmBtn.textContent = "×";
      rmBtn.addEventListener("click", (function (idx) {
        return function () {
          state.selectedSubtitlePaths.splice(idx, 1);
          renderSelectedSubtitleChips();
        };
      })(i));
      chip.appendChild(rmBtn);
      dom.selectedSubsChips.appendChild(chip);
    }
  }

  function ingestDroppedPaths(paths) {
    if (!Array.isArray(paths) || paths.length === 0) return;
    let addedSubs = 0;
    let setPrimary = false;
    for (let i = 0; i < paths.length; i += 1) {
      const p = String(paths[i] || "").trim();
      if (!p) continue;
      const ext = extname(p);
      if (SUBTITLE_EXTS.has(ext)) {
        if (!dom.atlasInput.value.trim() && paths.length === 1) {
          dom.atlasInput.value = p;
          setPrimary = true;
        } else if (state.selectedSubtitlePaths.indexOf(p) === -1) {
          state.selectedSubtitlePaths.push(p);
          addedSubs += 1;
        }
      } else {
        dom.atlasInput.value = p;
        setPrimary = true;
      }
    }
    if (addedSubs > 0) {
      renderSelectedSubtitleChips();
    }
    if (setPrimary || addedSubs > 0) {
      updateAtlasStepIndicator("idle");
      showSnackbar("已载入拖放文件");
    }
  }

  async function pickLocalMedia() {
    if (hasPyWebView() && typeof window.pywebview.api.pick_media_file === "function") {
      try {
        const res = await window.pywebview.api.pick_media_file();
        if (res && res.path) {
          dom.atlasInput.value = res.path;
          updateAtlasStepIndicator("idle");
        }
      } catch (err) {
        showSnackbar("打开文件对话框失败: " + err.message);
      }
      return;
    }
    dom.browserMediaFallback.click();
  }

  async function pickLocalSubtitles() {
    if (hasPyWebView() && typeof window.pywebview.api.pick_subtitle_files === "function") {
      try {
        const res = await window.pywebview.api.pick_subtitle_files();
        if (res && Array.isArray(res.paths) && res.paths.length > 0) {
          for (let i = 0; i < res.paths.length; i += 1) {
            if (state.selectedSubtitlePaths.indexOf(res.paths[i]) === -1) {
              state.selectedSubtitlePaths.push(res.paths[i]);
            }
          }
          renderSelectedSubtitleChips();
          updateAtlasStepIndicator("idle");
        }
      } catch (err) {
        showSnackbar("选择字幕失败: " + err.message);
      }
      return;
    }
    showSnackbar("浏览器预览模式下请直接粘贴本地绝对路径，桌面客户端支持原生多选对话框");
  }

  async function buildAtlasBook() {
    const inputTarget = dom.atlasInput.value.trim();
    if (!inputTarget) {
      showSnackbar("请先粘贴视频/播客链接，或选择本地视频/字幕文件");
      dom.atlasInput.focus();
      return;
    }

    const download = dom.chipDownload.classList.contains("is-selected");
    const rss = dom.chipRss.classList.contains("is-selected");
    const customTitle = dom.atlasTitleInput.value.trim();

    dom.atlasBuildBtn.disabled = true;
    dom.atlasResultCard.classList.add("hidden");
    dom.atlasProgress.classList.remove("hidden");
    dom.atlasProgressText.textContent = "正在解析媒体与字幕，构建交互式目录书…";
    updateAtlasStepIndicator("building");

    try {
      const payload = {
        input_target: inputTarget,
        download: download,
        rss: rss,
      };
      if (state.selectedSubtitlePaths.length > 0) {
        payload.subtitle_paths = state.selectedSubtitlePaths.slice();
      }
      if (customTitle) {
        payload.title = customTitle;
      }

      const res = await apiFetch("/api/atlas/build", {
        method: "POST",
        body: payload,
      });

      state.lastAtlasBuild = res;
      state.selectedRecentPath = res.html_path || "";
      dom.atlasResultTitle.textContent = res.title || "目录书生成完成";
      const kb = res.size_bytes ? Math.max(1, Math.round(res.size_bytes / 1024)) : 0;
      dom.atlasResultMeta.textContent =
        String(res.cues || 0) + " 条字幕 · " +
        String(res.chapters || 0) + " 个章节" +
        (kb ? " · " + kb + " KB" : "") +
        " · " + (res.html_path || "");
      dom.atlasResultCard.classList.remove("hidden");
      updateAtlasStepIndicator("done");
      loadRecentAtlases();
      showSnackbar("交互目录书已生成");
    } catch (err) {
      updateAtlasStepIndicator("idle");
      showSnackbar("生成失败: " + err.message);
    } finally {
      dom.atlasProgress.classList.add("hidden");
      dom.atlasBuildBtn.disabled = false;
    }
  }

  // ---------- M3 List-Detail Recent Atlases Library ----------
  async function loadRecentAtlases() {
    if (!dom.atlasRecentList) return;
    try {
      const res = await apiFetch("/api/atlas/recent");
      const items = (res && Array.isArray(res.items)) ? res.items : [];
      renderRecentAtlases(items);
    } catch (_err) {
      // Quietly keep existing list or empty state
    }
  }

  function highlightSelectedRecentCard(htmlPath) {
    state.selectedRecentPath = htmlPath || "";
    if (!dom.atlasRecentList) return;
    const cards = dom.atlasRecentList.querySelectorAll(".recent-item");
    for (let i = 0; i < cards.length; i += 1) {
      cards[i].classList.toggle(
        "is-selected",
        Boolean(state.selectedRecentPath) && cards[i].dataset.htmlPath === state.selectedRecentPath
      );
    }
  }

  function renderRecentAtlases(items) {
    if (!dom.atlasRecentList) return;
    const oldCards = dom.atlasRecentList.querySelectorAll(".recent-item");
    oldCards.forEach(function (node) { node.remove(); });
    if (dom.atlasRecentEmpty) {
      dom.atlasRecentEmpty.classList.toggle("hidden", items.length > 0);
    }
    const activePath =
      state.selectedRecentPath ||
      (state.lastAtlasBuild && state.lastAtlasBuild.html_path) ||
      (state.lastLiveExport && state.lastLiveExport.html_path) ||
      "";
    items.forEach(function (item) {
      const card = document.createElement("div");
      card.className = "recent-item";
      card.dataset.htmlPath = item.html_path || "";
      if (activePath && item.html_path === activePath) {
        card.classList.add("is-selected");
      }

      const titleEl = document.createElement("div");
      titleEl.className = "recent-item-title";
      titleEl.textContent = item.title || "ClipAtlas 目录书";
      titleEl.title = item.title || "";
      card.appendChild(titleEl);

      const metaEl = document.createElement("div");
      metaEl.className = "recent-item-meta";
      const kb = item.size_bytes ? Math.max(1, Math.round(item.size_bytes / 1024)) : 0;
      metaEl.textContent =
        String(item.cues || 0) + " 句 · " +
        String(item.chapters || 0) + " 章" +
        (kb ? " · " + kb + " KB" : "") +
        (item.created_at ? " · " + String(item.created_at).slice(5, 16) : "");
      card.appendChild(metaEl);

      const actions = document.createElement("div");
      actions.className = "recent-item-actions";

      const prevBtn = document.createElement("button");
      prevBtn.type = "button";
      prevBtn.className = "recent-chip-btn";
      prevBtn.textContent = "预览";
      prevBtn.addEventListener("click", function () {
        highlightSelectedRecentCard(item.html_path);
        openInAppPreview(item);
      });
      actions.appendChild(prevBtn);

      const webBtn = document.createElement("button");
      webBtn.type = "button";
      webBtn.className = "recent-chip-btn";
      webBtn.textContent = "浏览器";
      webBtn.addEventListener("click", function () {
        highlightSelectedRecentCard(item.html_path);
        openResultInBrowser(item);
      });
      actions.appendChild(webBtn);

      const dirBtn = document.createElement("button");
      dirBtn.type = "button";
      dirBtn.className = "recent-chip-btn";
      dirBtn.textContent = "文件夹";
      dirBtn.addEventListener("click", function () {
        highlightSelectedRecentCard(item.html_path);
        openResultFolder(item);
      });
      actions.appendChild(dirBtn);

      card.appendChild(actions);
      dom.atlasRecentList.appendChild(card);
    });
  }

  // ---------- Preview & Native Desktop Open Helpers ----------
  function openInAppPreview(resultObj) {
    if (!resultObj || !resultObj.preview_url) return;
    state.previewTarget = resultObj;
    dom.previewModalTitle.textContent = resultObj.title || "交互目录书预览";
    dom.previewIframe.src = resultObj.preview_url;
    dom.previewModal.classList.remove("hidden");
  }

  function closeInAppPreview() {
    dom.previewModal.classList.add("hidden");
    dom.previewIframe.src = "about:blank";
  }

  async function openResultInBrowser(resultObj) {
    if (!resultObj) return;
    const target = resultObj.html_path || resultObj.preview_url;
    if (hasPyWebView() && typeof window.pywebview.api.open_in_browser === "function" && target) {
      try {
        await window.pywebview.api.open_in_browser(target);
        return;
      } catch (_err) {}
    }
    if (resultObj.preview_url) {
      window.open(resultObj.preview_url, "_blank", "noopener");
    }
  }

  async function openResultFolder(resultObj) {
    if (!resultObj || !resultObj.html_path) return;
    if (hasPyWebView() && typeof window.pywebview.api.open_path_in_explorer === "function") {
      try {
        await window.pywebview.api.open_path_in_explorer(resultObj.html_path);
        return;
      } catch (err) {
        showSnackbar("打开文件夹失败: " + err.message);
        return;
      }
    }
    showSnackbar("已保存至: " + resultObj.html_path);
  }

  // ---------- Settings Drawer ----------
  function openSettingsDrawer() {
    hideSnackbar();
    state.clearApiKeyPending = false;
    syncSettingsToUI(state.settings, true);
    loadModels();
    loadRuntimeStatus();
    loadLocalMtStatus();
    highlightActivePreset();
    dom.drawerBackdrop.classList.add("is-open");
    dom.settingsDrawer.classList.add("is-open");
  }

  function closeSettingsDrawer() {
    stopLocalMtPolling();
    state.clearApiKeyPending = false;
    dom.drawerBackdrop.classList.remove("is-open");
    dom.settingsDrawer.classList.remove("is-open");
    syncSettingsToUI(state.settings, true);
  }

  async function saveSettingsFromDrawer() {
    const prevWidth = Number(state.settings.overlay_width) || 900;
    const prevLines = Number(state.settings.overlay_lines) || 2;
    const prevLocked = Boolean(state.settings.overlay_locked);

    const nextWidth = state.drawerOverlayWidth;
    const nextLines = state.drawerOverlayLines;
    const nextLocked = Boolean(dom.setOverlayLocked.checked);

    const payload = {
      asr_model: dom.setAsrModel.value,
      device_mode: dom.setDeviceMode.value,
      translator_mode: state.drawerTranslatorMode || dom.translatorSelect.value,
      translator_preset: state.drawerTranslatorPreset,
      api_base: dom.setApiBase.value.trim(),
      api_model: dom.setApiModel.value.trim(),
      ollama_base: dom.setOllamaBase.value.trim(),
      ollama_model: dom.setOllamaModel.value.trim(),
      translation_style: state.drawerTranslationStyle,
      translation_context_window: dom.setContextWindow ? Number(dom.setContextWindow.value) : 5,
      two_pass_refine: dom.setTwoPassRefine ? Boolean(dom.setTwoPassRefine.checked) : true,
      subtitle_punctuation:
        dom.setSubtitlePunctuation && !dom.setSubtitlePunctuation.checked ? "standard" : "clean",
      asr_filler_cleanup: dom.setAsrFillerCleanup ? Boolean(dom.setAsrFillerCleanup.checked) : true,
      fallback_to_free: dom.setFallbackToFree ? Boolean(dom.setFallbackToFree.checked) : true,
      hf_mirror: Boolean(dom.setHfMirror.checked),
      glossary: dom.setGlossary.value,
      reading_pace: state.drawerReadingPace,
      subtitle_mode: state.drawerSubtitleMode,
      idle_unload_s: dom.setIdleUnload ? Number(dom.setIdleUnload.value) : 120,
      overlay_font_size: Number(dom.setOverlaySize.value) || 22,
      overlay_opacity: Math.round(Number(dom.setOverlayOpacity.value) || 86) / 100,
      overlay_width: nextWidth,
      overlay_lines: nextLines,
      overlay_locked: nextLocked,
      show_english: Boolean(dom.setShowEnglish.checked),
      theme: state.theme,
    };

    const keyInput = dom.setApiKey.value.trim();
    if (keyInput) {
      payload.api_key = keyInput;
    } else if (state.clearApiKeyPending) {
      payload.clear_api_key = true;
    }

    dom.settingsSaveBtn.disabled = true;
    try {
      const updated = await apiFetch("/api/settings", {
        method: "POST",
        body: payload,
      });
      syncSettingsToUI(updated, true);

      // Sync live Win11 native overlay geometry & lock style if changed
      if (hasPyWebView()) {
        if (
          (nextWidth !== prevWidth || nextLines !== prevLines) &&
          typeof window.pywebview.api.resize_overlay_preset === "function"
        ) {
          window.pywebview.api.resize_overlay_preset(nextWidth, nextLines).catch(function () {});
        } else {
          if (nextWidth !== prevWidth && typeof window.pywebview.api.set_overlay_width_preset === "function") {
            window.pywebview.api.set_overlay_width_preset(nextWidth).catch(function () {});
          }
          if (nextLines !== prevLines && typeof window.pywebview.api.set_overlay_lines === "function") {
            window.pywebview.api.set_overlay_lines(nextLines).catch(function () {});
          }
        }
        if (nextLocked !== prevLocked && typeof window.pywebview.api.set_overlay_click_through === "function") {
          window.pywebview.api.set_overlay_click_through(nextLocked).catch(function () {});
        }
      }

      closeSettingsDrawer();
      showSnackbar("设置已保存");
    } catch (err) {
      showSnackbar("保存设置失败: " + err.message);
    } finally {
      dom.settingsSaveBtn.disabled = false;
    }
  }

  // ---------- Event Binding ----------
  function bindEvents() {
    dom.tabBtnLive.addEventListener("click", function () { switchTab("live"); });
    dom.tabBtnAtlas.addEventListener("click", function () { switchTab("atlas"); });

    dom.themeToggleBtn.addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark", true);
    });

    dom.settingsOpenBtn.addEventListener("click", openSettingsDrawer);
    if (dom.supportingOpenSettingsBtn) {
      dom.supportingOpenSettingsBtn.addEventListener("click", openSettingsDrawer);
    }
    if (dom.railFabBtn) {
      dom.railFabBtn.addEventListener("click", function () {
        if (state.activeTab !== "live") switchTab("live");
        toggleLiveTranslation();
      });
    }
    if (dom.refreshRecentBtn) {
      dom.refreshRecentBtn.addEventListener("click", loadRecentAtlases);
    }
    dom.settingsCloseBtn.addEventListener("click", closeSettingsDrawer);
    dom.settingsCancelBtn.addEventListener("click", closeSettingsDrawer);
    dom.drawerBackdrop.addEventListener("click", closeSettingsDrawer);
    dom.settingsSaveBtn.addEventListener("click", saveSettingsFromDrawer);

    dom.setAsrModel.addEventListener("change", renderSelectedModelInfo);

    dom.presetPills.addEventListener("click", function (e) {
      const btn = e.target.closest(".preset-pill");
      if (!btn || !btn.dataset.preset) return;
      applyTranslationPreset(btn.dataset.preset);
    });

    if (dom.setApiBase) {
      dom.setApiBase.addEventListener("input", function () {
        updateTranslationFormVisibility();
      });
    }

    if (dom.testTranslatorBtn) {
      dom.testTranslatorBtn.addEventListener("click", testTranslatorConnection);
    }

    if (dom.detectLocalBtn) {
      dom.detectLocalBtn.addEventListener("click", detectLocalAiServers);
    }

    if (dom.localMtInstallBtn) {
      dom.localMtInstallBtn.addEventListener("click", installOrUseLocalMt);
    }

    if (dom.localMtStopBtn) {
      dom.localMtStopBtn.addEventListener("click", stopLocalMt);
    }

    if (dom.setTranslationStyle) {
      dom.setTranslationStyle.addEventListener("click", function (e) {
        const btn = e.target.closest(".seg-opt");
        if (!btn || !btn.dataset.style) return;
        setDrawerTranslationStyleUI(btn.dataset.style);
      });
    }

    if (dom.styleSelect) {
      dom.styleSelect.addEventListener("change", function () {
        const styleKey = dom.styleSelect.value || "colloquial";
        state.settings.translation_style = styleKey;
        setDrawerTranslationStyleUI(styleKey);
        apiFetch("/api/settings", {
          method: "POST",
          body: { translation_style: styleKey },
        })
          .then(function (updated) {
            syncSettingsToUI(updated, false);
            const lbl = (state.stylesMap[styleKey] && state.stylesMap[styleKey].label) || styleKey;
            showSnackbar("翻译风格已切换为「" + lbl + "」");
          })
          .catch(function (err) {
            showSnackbar("切换风格失败: " + err.message);
          });
      });
    }

    if (dom.retranslateAllBtn) {
      dom.retranslateAllBtn.addEventListener("click", retranslateAllSubtitles);
    }

    dom.setOverlayWidth.addEventListener("click", function (e) {
      const btn = e.target.closest(".seg-opt");
      if (!btn || !btn.dataset.width) return;
      setDrawerOverlayWidthUI(Number(btn.dataset.width));
    });

    dom.setOverlayLines.addEventListener("click", function (e) {
      const btn = e.target.closest(".seg-opt");
      if (!btn || !btn.dataset.lines) return;
      setDrawerOverlayLinesUI(Number(btn.dataset.lines));
    });

    if (dom.pacePills) {
      dom.pacePills.addEventListener("click", function (e) {
        const btn = e.target.closest(".seg-opt");
        if (!btn || !btn.dataset.pace) return;
        setDrawerReadingPaceUI(btn.dataset.pace);
      });
    }

    if (dom.setSubtitleMode) {
      dom.setSubtitleMode.addEventListener("click", function (e) {
        const btn = e.target.closest(".seg-opt");
        if (!btn || !btn.dataset.mode) return;
        setDrawerSubtitleModeUI(btn.dataset.mode);
      });
    }

    if (dom.releaseMemoryBtn) {
      dom.releaseMemoryBtn.addEventListener("click", releaseModelMemory);
    }

    if (dom.installCudaBtn) {
      dom.installCudaBtn.addEventListener("click", toggleCudaRuntimePack);
    }

    if (dom.quickPaceBtn) {
      dom.quickPaceBtn.addEventListener("click", function () {
        const cur = state.settings.reading_pace || "balanced";
        const idx = PACE_ORDER.indexOf(cur);
        const next = PACE_ORDER[(idx + 1) % PACE_ORDER.length];
        state.settings.reading_pace = next;
        setDrawerReadingPaceUI(next);
        renderQuickPaceUI(next);
        apiFetch("/api/settings", {
          method: "POST",
          body: { reading_pace: next },
        })
          .then(function (updated) {
            syncSettingsToUI(updated, false);
            showSnackbar("阅读节奏已切换为「" + PACE_LABELS[next] + "」");
          })
          .catch(function (err) {
            showSnackbar("切换节奏失败: " + err.message);
          });
      });
    }

    dom.toggleKeyVis.addEventListener("click", function () {
      dom.setApiKey.type = dom.setApiKey.type === "password" ? "text" : "password";
    });

    dom.clearApiKeyBtn.addEventListener("click", function () {
      state.clearApiKeyPending = true;
      dom.setApiKey.value = "";
      dom.setApiKey.placeholder = "保存后将清除已存 API Key";
      dom.clearApiKeyBtn.classList.add("hidden");
    });

    dom.setOverlaySize.addEventListener("input", function () {
      dom.setOverlaySizeVal.textContent = dom.setOverlaySize.value + "px";
    });

    dom.setOverlayOpacity.addEventListener("input", function () {
      dom.setOverlayOpacityVal.textContent = dom.setOverlayOpacity.value + "%";
    });

    // Live tab actions
    dom.liveToggleBtn.addEventListener("click", toggleLiveTranslation);
    dom.overlayToggleBtn.addEventListener("click", toggleOverlayWindow);
    dom.overlayLockBtn.addEventListener("click", toggleOverlayClickThrough);
    dom.demoLiveBtn.addEventListener("click", startDemoLive);
    dom.refreshDevicesBtn.addEventListener("click", function () { loadDevices(true); });

    dom.translatorSelect.addEventListener("change", function () {
      const mode = dom.translatorSelect.value;
      state.settings.translator_mode = mode;
      state.drawerTranslatorMode = mode;
      state.drawerTranslatorPreset = inferPresetId(mode, dom.setApiBase.value, dom.setApiModel.value);
      highlightActivePreset();
      apiFetch("/api/settings", {
        method: "POST",
        body: { translator_mode: mode },
      }).then(function (updated) {
        syncSettingsToUI(updated, false);
        showSnackbar("已切换翻译引擎");
      }).catch(function (err) {
        showSnackbar("切换失败: " + err.message);
      });
    });

    // Feed search & star filter
    dom.feedSearchInput.addEventListener("input", function () {
      state.searchQuery = dom.feedSearchInput.value.trim();
      dom.feedSearchClear.classList.toggle("hidden", !state.searchQuery);
      applyFeedFilters();
    });

    dom.feedSearchClear.addEventListener("click", function () {
      dom.feedSearchInput.value = "";
      state.searchQuery = "";
      dom.feedSearchClear.classList.add("hidden");
      applyFeedFilters();
      dom.feedSearchInput.focus();
    });

    dom.feedStarFilter.addEventListener("click", function () {
      state.starFilterOnly = !state.starFilterOnly;
      dom.feedStarFilter.classList.toggle("is-active", state.starFilterOnly);
      dom.feedStarFilter.setAttribute("aria-pressed", String(state.starFilterOnly));
      applyFeedFilters();
    });

    dom.autoscrollBtn.addEventListener("click", function () {
      setAutoScrollState(!state.autoScroll, !state.autoScroll);
    });

    // Smart auto-scroll detection + Floating MD3 "Back to Bottom" pill
    dom.liveFeed.addEventListener("scroll", function () {
      if (state.segmentOrder.length === 0) return;
      const distFromBottom = dom.liveFeed.scrollHeight - dom.liveFeed.scrollTop - dom.liveFeed.clientHeight;
      if (distFromBottom > 48) {
        if (state.autoScroll) {
          setAutoScrollState(false, false);
        }
        dom.scrollBottomPill.classList.remove("hidden");
      } else if (distFromBottom < 20) {
        dom.scrollBottomPill.classList.add("hidden");
        if (!state.autoScroll) {
          setAutoScrollState(true, false);
        }
      }
    });

    dom.scrollBottomPill.addEventListener("click", function () {
      setAutoScrollState(true, true);
    });

    dom.exportAtlasBtn.addEventListener("click", exportLiveToAtlas);
    dom.exportSrtBtn.addEventListener("click", function () { exportLiveFile("srt"); });
    dom.exportMdBtn.addEventListener("click", function () { exportLiveFile("md"); });
    dom.copySubtitlesBtn.addEventListener("click", copyBilingualSubtitles);
    dom.clearLiveBtn.addEventListener("click", clearLiveSession);

    dom.liveExportPreviewBtn.addEventListener("click", function () { openInAppPreview(state.lastLiveExport); });
    dom.liveExportBrowserBtn.addEventListener("click", function () { openResultInBrowser(state.lastLiveExport); });
    dom.liveExportFolderBtn.addEventListener("click", function () { openResultFolder(state.lastLiveExport); });

    // Atlas tab actions + Drag-and-Drop
    dom.atlasInput.addEventListener("input", function () {
      updateAtlasStepIndicator("idle");
    });

    dom.pickMediaBtn.addEventListener("click", pickLocalMedia);
    dom.pickSubsBtn.addEventListener("click", pickLocalSubtitles);
    dom.browserMediaFallback.addEventListener("change", function () {
      const f = dom.browserMediaFallback.files && dom.browserMediaFallback.files[0];
      if (f) {
        dom.atlasInput.value = f.path || f.name;
        updateAtlasStepIndicator("idle");
      }
      dom.browserMediaFallback.value = "";
    });

    // HTML5 Drag & Drop on Atlas dropzone
    ["dragenter", "dragover"].forEach(function (evtName) {
      dom.atlasDropzone.addEventListener(evtName, function (e) {
        e.preventDefault();
        e.stopPropagation();
        dom.atlasDropzone.classList.add("is-dragover");
      });
    });

    ["dragleave", "drop"].forEach(function (evtName) {
      dom.atlasDropzone.addEventListener(evtName, function (e) {
        e.preventDefault();
        e.stopPropagation();
        dom.atlasDropzone.classList.remove("is-dragover");
      });
    });

    dom.atlasDropzone.addEventListener("drop", function (e) {
      const dt = e.dataTransfer;
      if (!dt) return;
      const paths = [];
      if (dt.files && dt.files.length > 0) {
        for (let i = 0; i < dt.files.length; i += 1) {
          const f = dt.files[i];
          const p = f.pywebviewFullPath || f.path || f.name;
          if (p) paths.push(p);
        }
      }
      if (paths.length > 0) {
        ingestDroppedPaths(paths);
        return;
      }
      const droppedText = dt.getData("text/uri-list") || dt.getData("text/plain");
      if (droppedText && droppedText.trim()) {
        dom.atlasInput.value = droppedText.trim();
        updateAtlasStepIndicator("idle");
        showSnackbar("已粘贴拖放链接");
      }
    });

    // Native PyWebView full-path drag-and-drop CustomEvent
    window.addEventListener("clipatlas-file-drop", function (e) {
      if (e && e.detail && Array.isArray(e.detail.paths) && e.detail.paths.length > 0) {
        if (state.activeTab !== "atlas") {
          switchTab("atlas");
        }
        ingestDroppedPaths(e.detail.paths);
      }
    });

    dom.chipDownload.addEventListener("click", function () {
      const next = !dom.chipDownload.classList.contains("is-selected");
      dom.chipDownload.classList.toggle("is-selected", next);
      dom.chipDownload.setAttribute("aria-pressed", String(next));
    });

    dom.chipRss.addEventListener("click", function () {
      const next = !dom.chipRss.classList.contains("is-selected");
      dom.chipRss.classList.toggle("is-selected", next);
      dom.chipRss.setAttribute("aria-pressed", String(next));
    });

    dom.atlasBuildBtn.addEventListener("click", buildAtlasBook);
    dom.atlasPreviewBtn.addEventListener("click", function () { openInAppPreview(state.lastAtlasBuild); });
    dom.atlasBrowserBtn.addEventListener("click", function () { openResultInBrowser(state.lastAtlasBuild); });
    dom.atlasFolderBtn.addEventListener("click", function () { openResultFolder(state.lastAtlasBuild); });

    // Preview modal
    dom.previewCloseBtn.addEventListener("click", closeInAppPreview);
    dom.previewModal.addEventListener("click", function (e) {
      if (e.target === dom.previewModal) {
        closeInAppPreview();
      }
    });
    dom.previewOpenBrowserBtn.addEventListener("click", function () {
      openResultInBrowser(state.previewTarget);
    });

    // Keyboard shortcuts
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        if (!dom.previewModal.classList.contains("hidden")) {
          closeInAppPreview();
        } else if (dom.settingsDrawer.classList.contains("is-open")) {
          closeSettingsDrawer();
        }
      }
    });

    // Listen for PyWebView native overlay state sync (including global hotkeys Alt+Shift+S/L)
    window.addEventListener("clipatlas-overlay-state", function (e) {
      if (!e || !e.detail) return;
      if (typeof e.detail.visible === "boolean") {
        updateOverlayButtonUI(e.detail.visible);
      }
      if (typeof e.detail.locked === "boolean") {
        updateOverlayLockUI(e.detail.locked);
      }
      if (typeof e.detail.width_px === "number") {
        setDrawerOverlayWidthUI(e.detail.width_px);
      }
      if (typeof e.detail.lines === "number") {
        setDrawerOverlayLinesUI(e.detail.lines);
      }
    });
  }

  // ---------- Boot ----------
  function init() {
    try {
      const savedTheme = window.localStorage.getItem("clipatlas_theme");
      if (savedTheme === "dark" || savedTheme === "light") {
        applyTheme(savedTheme, false);
      }
    } catch (_e) {}

    bindEvents();
    updateAtlasStepIndicator("idle");
    loadHealth().finally(function () {
      loadDevices(false);
      loadRuntimeStatus();
    });
    loadSettings();
    loadModels();
    loadPresets();
    loadRecentAtlases();
    loadHistory().finally(function () {
      connectSSE();
    });

    window.addEventListener("pywebviewready", function () {
      if (hasPyWebView()) {
        if (typeof window.pywebview.api.set_window_theme === "function") {
          window.pywebview.api.set_window_theme(state.theme).catch(function () {});
        }
        if (typeof window.pywebview.api.get_overlay_state === "function") {
          window.pywebview.api.get_overlay_state().then(function (res) {
            if (!res) return;
            if (typeof res.visible === "boolean") updateOverlayButtonUI(res.visible);
            if (typeof res.locked === "boolean") updateOverlayLockUI(res.locked);
          }).catch(function () {});
        }
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
