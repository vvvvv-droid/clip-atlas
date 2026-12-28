/* ==========================================================================
   ClipAtlas Studio — Cinema-Grade Readable Floating Subtitle Overlay (v0.3)
   Smart SubtitleReadingBuffer • Rolling 1/2/3-Line Teleprompter • Hover-Freeze
   Dedicated Non-Overwriting Live-Draft Footer • 40-Cue History Scrubbing
   Pure textContent DOM APIs • Zero external requests
   ========================================================================== */

(function () {
  "use strict";

  const MAX_HISTORY = 40;
  const OPACITY_STEPS = [0.68, 0.86, 0.95];
  const WIDTH_PRESETS = [
    { key: "compact", px: 680, label: "紧凑" },
    { key: "standard", px: 900, label: "标准" },
    { key: "wide", px: 1120, label: "宽屏" },
  ];
  const PACE_PRESETS = [
    { key: "brisk", mult: 0.0, label: "实时" },
    { key: "balanced", mult: 1.0, label: "标准" },
    { key: "relaxed", mult: 1.35, label: "慢读" },
  ];
  const PACE_MAP = {
    brisk: PACE_PRESETS[0],
    balanced: PACE_PRESETS[1],
    relaxed: PACE_PRESETS[2],
  };

  const state = {
    // Visual & Reading Preferences
    fontSize: 22,
    opacity: 0.86,
    showEnglish: true,
    lines: 2, // Default 2-line smooth rolling teleprompter (1 | 2 | 3)
    widthPx: 900,
    locked: false,
    pace: "brisk", // "brisk" (zero-lag live conveyor) | "balanced" | "relaxed"
    subtitleMode: "fast", // "fast" (live sync bilingual) | "steady"
    minHoldMs: 1800, // Configurable via settings.min_hold_ms

    // Runtime & Interaction State
    running: false,
    paused: false,
    hovered: false,
    scrubOffset: 0, // 0 = live latest, -1 = 1 cue back, ...
    lastRenderedCurrentKey: "",
    lastWheelTs: 0,

    // Dedicated Live-Draft State (is_final === false ONLY)
    draftId: null,
    draftText: "",
    draftExpireTimer: null,

    // Transport
    sse: null,
    retryTimer: null,
  };

  const dom = {
    pill: document.getElementById("overlay-pill"),
    chrome: document.getElementById("overlay-chrome"),
    toolbar: document.getElementById("overlay-toolbar"),
    audioIndicator: document.getElementById("ov-audio-indicator"),
    lockBadge: document.getElementById("ov-lock-badge"),
    statePill: document.getElementById("ov-state-pill"),
    returnLiveBtn: document.getElementById("ov-return-live-btn"),
    dragGrip: document.getElementById("ov-drag-grip"),
    historyStack: document.getElementById("ov-history-stack"),
    prev2: document.getElementById("ov-prev-2"),
    prev: document.getElementById("ov-prev"),
    zh: document.getElementById("ov-zh"),
    en: document.getElementById("ov-en"),
    draftBar: document.getElementById("overlay-draft-bar"),
    draftText: document.getElementById("overlay-draft-text"),
    prevBtn: document.getElementById("ov-prev-btn"),
    nextBtn: document.getElementById("ov-next-btn"),
    pauseBtn: document.getElementById("ov-pause-btn"),
    paceBtn: document.getElementById("ov-pace-btn"),
    paceLabel: document.getElementById("ov-pace-label"),
    linesBtn: document.getElementById("ov-lines-btn"),
    bilingualBtn: document.getElementById("ov-bilingual-btn"),
    fontDec: document.getElementById("ov-font-dec"),
    fontInc: document.getElementById("ov-font-inc"),
    opacityBtn: document.getElementById("ov-opacity-btn"),
    widthBtn: document.getElementById("ov-width-btn"),
    lockBtn: document.getElementById("ov-lock-btn"),
    closeBtn: document.getElementById("ov-close-btn"),
  };

  function hasPyWebView() {
    return Boolean(window.pywebview && window.pywebview.api);
  }

  function clamp(num, lo, hi) {
    return Math.max(lo, Math.min(hi, num));
  }

  function normalizeLines(raw) {
    const n = Number(raw);
    if (!Number.isFinite(n)) return 2;
    if (n <= 1) return 1;
    if (n >= 3) return 3;
    return 2;
  }

  function normalizePace(raw) {
    const key = String(raw || "").trim().toLowerCase();
    return PACE_MAP[key] ? key : "brisk";
  }

  function findWidthPreset(px) {
    const n = Number(px) || 900;
    if (n <= 760) return WIDTH_PRESETS[0];
    if (n >= 1020) return WIDTH_PRESETS[2];
    return WIDTH_PRESETS[1];
  }

  function estimateReadingMs(zh, en) {
    const zhText = String(zh || "").trim();
    if (zhText) {
      return clamp(Math.round(zhText.length * 185 + 1250), 2400, 6200);
    }
    const words = String(en || "").trim().split(/\s+/).filter(Boolean).length;
    return clamp(Math.round(words * 280 + 1400), 2400, 6200);
  }

  // ========================================================================
  // Smart Reading-Speed Pacer (`SubtitleReadingBuffer`)
  // Guarantees minimum dwell time per finalized sentence, never drops cues,
  // supports in-place refinement by ID, hover-freeze, manual pause & 40-cue scrub.
  // ========================================================================
  class SubtitleReadingBuffer {
    constructor(onChange) {
      this._onChange = onChange;
      this.history = [];      // Committed cues already shown on screen (up to MAX_HISTORY)
      this.pendingQueue = []; // Ordered FIFO of finalized cues waiting to advance
      this._timer = null;
      this._idleStage = "idle";
      this._idleMessage = "等待英文视频音频…";
    }

    isFrozen() {
      return state.paused || (state.hovered && !state.locked) || state.scrubOffset < 0;
    }

    getCurrentLiveCue() {
      return this.history.length > 0 ? this.history[this.history.length - 1] : null;
    }

    computeHoldMs(cue) {
      // Zero-Lag Live Conveyor ("brisk" / 实时): never pile up FIFO timeline lag!
      // Previous sentences glide upward into the 2/3-line rolling history stack where
      // they remain bright & readable for 6–10+ seconds while new cues lock immediately.
      if (state.pace === "brisk") {
        return 260;
      }

      const paceInfo = PACE_MAP[state.pace] || PACE_MAP.balanced;
      const minHold = clamp(Number(state.minHoldMs) || 3200, 1000, 6500);
      const cueReading =
        cue && Number(cue.reading_ms) > 0
          ? Number(cue.reading_ms)
          : minHold;

      // Preserve standard >=1800ms floor in normal usage, while respecting lower explicit min_hold_ms (e.g. 1500ms)
      const normalFloor = minHold < 1800 ? Math.max(1100, minHold) : 1800;
      const baseHold = clamp(
        Math.round(Math.max(minHold, cueReading) * paceInfo.mult),
        normalFloor,
        6500
      );

      // Gentle backlog catch-up when 3+ finalized cues are waiting: scale down smoothly without ever flashing
      if (this.pendingQueue.length >= 3) {
        const catchupFloor = minHold < 1800 ? Math.max(1150, Math.round(minHold * 0.75)) : 1800;
        return Math.max(catchupFloor, Math.round(baseHold * 0.72));
      }
      return baseHold;
    }

    _clearTimer() {
      if (this._timer !== null) {
        window.clearTimeout(this._timer);
        this._timer = null;
      }
    }

    _findCueById(id) {
      for (let i = this.pendingQueue.length - 1; i >= 0; i -= 1) {
        if (this.pendingQueue[i].id === id) {
          return { list: "pending", index: i, cue: this.pendingQueue[i] };
        }
      }
      for (let i = this.history.length - 1; i >= 0; i -= 1) {
        if (this.history[i].id === id) {
          return { list: "history", index: i, cue: this.history[i] };
        }
      }
      return null;
    }

    _commitNext(cue, animate) {
      cue.shownAt = performance.now();
      this.history.push(cue);
      if (this.history.length > MAX_HISTORY) {
        const overflow = this.history.length - MAX_HISTORY;
        this.history.splice(0, overflow);
      }
      this._onChange(Boolean(animate));
    }

    hydrateHistory(segments) {
      this._clearTimer();
      this.history = [];
      this.pendingQueue = [];
      state.scrubOffset = 0;

      const finals = (Array.isArray(segments) ? segments : []).filter(function (s) {
        return s && s.is_final !== false && ((s.zh || "").trim() || (s.en || "").trim());
      });
      const tail = finals.slice(-MAX_HISTORY);
      const now = performance.now();
      for (let i = 0; i < tail.length; i += 1) {
        const s = tail[i];
        const zh = (s.zh || "").trim();
        const en = (s.en || "").trim();
        this.history.push({
          id: s.id !== undefined && s.id !== null ? String(s.id) : "hist-" + String(i),
          zh: zh,
          en: en,
          reading_ms: Number(s.reading_ms) > 0 ? Number(s.reading_ms) : estimateReadingMs(zh, en),
          translating: Boolean(s.translating),
          refined: Boolean(s.refined),
          shownAt: now,
        });
      }
      this._onChange(false);
    }

    ingestFinal(seg, isUpdateOnly) {
      if (!seg) return;
      const zh = (seg.zh || "").trim();
      const en = (seg.en || "").trim();
      if (!zh && !en) return;

      const segId =
        seg.id !== undefined && seg.id !== null
          ? String(seg.id)
          : "cue-" + String(Date.now()) + "-" + String(Math.random()).slice(2, 6);
      const readingMs =
        Number(seg.reading_ms) > 0
          ? Number(seg.reading_ms)
          : estimateReadingMs(zh, en);

      // 1. Seamless In-Place Refinement when matching existing ID in queue or visible history
      const found = this._findCueById(segId);
      if (found) {
        const target = found.cue;
        const hadZh = Boolean(target.zh);
        const wasRefined = Boolean(target.refined);
        const incomingRefined = Boolean(seg.refined);
        if (zh) target.zh = zh;
        if (en) target.en = en;
        if (incomingRefined) target.refined = true;
        if (Number(seg.reading_ms) > 0) {
          target.reading_ms = Number(seg.reading_ms);
        } else if (zh) {
          target.reading_ms = estimateReadingMs(target.zh, target.en);
        }
        target.translating = Boolean(seg.translating);

        // If the currently visible sentence just received its Chinese translation for the first time,
        // anchor its reading dwell timer from now so the user gets full reading time for the Chinese text!
        const isCurrentLive =
          found.list === "history" && found.index === this.history.length - 1;
        if (isCurrentLive) {
          if (!hadZh && Boolean(target.zh)) {
            target.shownAt = performance.now();
            this.scheduleNext();
          } else if (seg.merged) {
            const now = performance.now();
            const needed = this.computeHoldMs(target);
            const elapsed = now - target.shownAt;
            if (needed - elapsed < 1600) {
              target.shownAt = now - Math.max(0, needed - 1600);
            }
            this.scheduleNext();
          }
        }
        this._onChange(false);
        if (isCurrentLive && !wasRefined && incomingRefined && dom.zh) {
          dom.zh.classList.remove("ov-refined-glow");
          void dom.zh.offsetWidth;
          dom.zh.classList.add("ov-refined-glow");
        }
        return;
      }

      // Never yank overlay to an unknown/old cue on star/edit update-only events
      if (isUpdateOnly) {
        return;
      }

      const cue = {
        id: segId,
        zh: zh,
        en: en,
        reading_ms: readingMs,
        translating: Boolean(seg.translating),
        shownAt: 0,
      };

      // 2. If frozen (hover/pause/scrub), always enqueue safely without altering what user is reading
      if (this.isFrozen()) {
        this.pendingQueue.push(cue);
        this._onChange(false);
        return;
      }

      // 3. First cue ever -> show immediately (0ms delay)
      if (this.history.length === 0) {
        this._commitNext(cue, true);
        return;
      }

      // 4. If no backlog and current cue has already satisfied its minimum dwell time -> advance immediately
      const current = this.getCurrentLiveCue();
      if (this.pendingQueue.length === 0 && current) {
        const elapsed = performance.now() - current.shownAt;
        const requiredHold = this.computeHoldMs(current);
        if (elapsed >= requiredHold) {
          this._commitNext(cue, true);
          return;
        }
      }

      // 5. Otherwise buffer in strict FIFO order and schedule exact dwell advancement
      this.pendingQueue.push(cue);
      this._onChange(false);
      if (this._timer === null || this.pendingQueue.length === 3) {
        this.scheduleNext();
      }
    }

    scheduleNext() {
      this._clearTimer();
      if (this.isFrozen() || this.pendingQueue.length === 0) {
        return;
      }

      const current = this.getCurrentLiveCue();
      if (!current) {
        const first = this.pendingQueue.shift();
        if (first) {
          this._commitNext(first, true);
        }
        if (this.pendingQueue.length > 0) {
          this.scheduleNext();
        }
        return;
      }

      const requiredHold = this.computeHoldMs(current);
      const elapsed = performance.now() - current.shownAt;
      const remaining = Math.max(0, Math.round(requiredHold - elapsed));

      this._timer = window.setTimeout(() => {
        this._timer = null;
        if (this.isFrozen() || this.pendingQueue.length === 0) {
          return;
        }
        const nextCue = this.pendingQueue.shift();
        if (nextCue) {
          this._commitNext(nextCue, true);
        }
        if (this.pendingQueue.length > 0) {
          this.scheduleNext();
        }
      }, remaining);
    }

    onFreezeStateChanged() {
      if (this.isFrozen()) {
        this._clearTimer();
      } else if (state.pace === "brisk" && this.pendingQueue.length > 0) {
        // Zero-lag live snap: flush all cues collected during hover/pause straight into
        // the rolling history stack so user sees the latest live speech immediately while
        // previous sentences remain right above & in 40-cue scroll-back history!
        this._clearTimer();
        const now = performance.now();
        while (this.pendingQueue.length > 0) {
          const item = this.pendingQueue.shift();
          if (item) {
            item.shownAt = now;
            this.history.push(item);
          }
        }
        if (this.history.length > MAX_HISTORY) {
          this.history.splice(0, this.history.length - MAX_HISTORY);
        }
        this._onChange(true);
        return;
      } else {
        this.scheduleNext();
      }
      this._onChange(false);
    }

    onTimingConfigChanged() {
      if (!this.isFrozen() && this.pendingQueue.length > 0) {
        this.scheduleNext();
      }
      this._onChange(false);
    }

    scrub(delta) {
      if (this.history.length <= 1 && state.scrubOffset === 0) {
        return;
      }
      const minOffset = -(this.history.length - 1);
      const nextOffset = clamp(state.scrubOffset + delta, minOffset, 0);
      if (nextOffset === state.scrubOffset) return;
      state.scrubOffset = nextOffset;
      this.onFreezeStateChanged();
    }

    returnToLive() {
      if (state.scrubOffset === 0 && !state.paused) return;
      state.scrubOffset = 0;
      state.paused = false;
      this.onFreezeStateChanged();
    }

    setIdleStatus(stage, message) {
      this._idleStage = stage || "idle";
      if (message) this._idleMessage = message;
      this._onChange(false);
    }

    clear() {
      this._clearTimer();
      this.history = [];
      this.pendingQueue = [];
      state.scrubOffset = 0;
      state.paused = false;
      state.lastRenderedCurrentKey = "";
      this._idleStage = "idle";
      this._idleMessage = "等待英文视频音频…";
      this._onChange(false);
    }
  }

  const readingBuffer = new SubtitleReadingBuffer(function (animateEnter) {
    renderOverlayContent(animateEnter);
  });

  // Expose read-only diagnostic hook for deterministic testing/debugging
  window.__clipAtlasOverlayBuffer = readingBuffer;

  // ========================================================================
  // Dedicated Live-Draft Micro-Line (NEVER overwrites committed subtitles!)
  // ========================================================================
  function clearDraftBar() {
    if (state.draftExpireTimer !== null) {
      window.clearTimeout(state.draftExpireTimer);
      state.draftExpireTimer = null;
    }
    state.draftId = null;
    state.draftText = "";
    dom.draftText.textContent = "";
    dom.draftBar.classList.add("is-empty");
    dom.draftBar.classList.remove("has-draft", "has-zh-draft");
  }

  function updateDraftBar(seg) {
    if (!seg) return;
    const rawZh = (seg.zh || "").trim();
    const rawEn = (seg.en || "").trim();
    const hasLiveZh = Boolean(rawZh) && state.subtitleMode === "fast";
    const display = hasLiveZh ? rawZh : (rawEn || rawZh);
    if (!display) return;

    state.draftId = seg.id !== undefined && seg.id !== null ? String(seg.id) : null;
    state.draftText = display;
    dom.draftText.textContent = (hasLiveZh ? "实时 · " : "听写 · ") + display;
    dom.draftBar.classList.remove("is-empty");
    dom.draftBar.classList.add("has-draft");
    dom.draftBar.classList.toggle("has-zh-draft", hasLiveZh);

    if (state.draftExpireTimer !== null) {
      window.clearTimeout(state.draftExpireTimer);
    }
    state.draftExpireTimer = window.setTimeout(function () {
      state.draftExpireTimer = null;
      clearDraftBar();
    }, 5500);
  }

  // ========================================================================
  // Visual Preferences & Rendering
  // ========================================================================
  function applyVisualPrefs() {
    const clampedSize = clamp(Math.round(Number(state.fontSize) || 22), 16, 34);
    const clampedOpacity = clamp(Number(state.opacity) || 0.86, 0.5, 0.96);
    const widthInfo = findWidthPreset(state.widthPx);
    const lines = normalizeLines(state.lines);
    const paceInfo = PACE_MAP[normalizePace(state.pace)];

    state.fontSize = clampedSize;
    state.opacity = clampedOpacity;
    state.widthPx = widthInfo.px;
    state.lines = lines;
    state.pace = paceInfo.key;

    dom.pill.style.setProperty("--ov-font-size", String(clampedSize) + "px");
    dom.pill.style.setProperty("--ov-opacity", String(clampedOpacity));
    dom.pill.classList.toggle("is-locked", state.locked);
    dom.pill.classList.toggle("lines-1", lines === 1);
    dom.pill.classList.toggle("lines-2", lines === 2);
    dom.pill.classList.toggle("lines-3", lines === 3);

    dom.lockBadge.classList.toggle("hidden", !state.locked);

    dom.bilingualBtn.classList.toggle("is-active", state.showEnglish);
    dom.bilingualBtn.textContent = state.showEnglish ? "双语" : "仅中";
    dom.opacityBtn.textContent = String(Math.round(clampedOpacity * 100)) + "%";
    dom.linesBtn.textContent = String(lines) + "行";
    dom.linesBtn.classList.toggle("is-active", lines >= 2);
    if (dom.paceLabel) {
      dom.paceLabel.textContent = paceInfo.label;
    } else {
      dom.paceBtn.textContent = paceInfo.label;
    }
    dom.paceBtn.classList.toggle("is-active", paceInfo.key === "brisk" || paceInfo.key === "relaxed");
    dom.widthBtn.textContent = widthInfo.label;
    dom.lockBtn.classList.toggle("is-active", state.locked);

    renderOverlayContent(false);
  }

  function triggerSmoothCueTransition() {
    dom.zh.classList.remove("ov-animate-in");
    void dom.zh.offsetWidth;
    dom.zh.classList.add("ov-animate-in");
  }

  function renderStatusChrome() {
    const qLen = readingBuffer.pendingQueue.length;
    const isScrubbing = state.scrubOffset < 0;
    const isManualPause = state.paused;
    const isHoverFreeze = state.hovered && !state.locked && !isManualPause && !isScrubbing;
    const hasSubtitles = readingBuffer.history.length > 0;

    // Pause button state
    dom.pauseBtn.textContent = isManualPause ? "▶" : "⏸";
    dom.pauseBtn.classList.toggle("is-active", isManualPause);
    dom.pauseBtn.title = isManualPause ? "继续滚动字幕" : "定格阅读当前字幕";

    // History nav button disabled states
    const canPrev = readingBuffer.history.length > 1 && state.scrubOffset > -(readingBuffer.history.length - 1);
    const canNext = state.scrubOffset < 0;
    dom.prevBtn.disabled = !canPrev;
    dom.nextBtn.disabled = !canNext;

    // Return-to-live pill (visible when scrubbing history)
    if (isScrubbing) {
      const qSuffix = qLen > 0 ? " (+" + String(qLen) + ")" : "";
      dom.returnLiveBtn.textContent = "回看 " + String(state.scrubOffset) + qSuffix + " · 回最新";
      dom.returnLiveBtn.classList.remove("hidden");
    } else {
      dom.returnLiveBtn.classList.add("hidden");
    }

    // Freeze / Queue status pill
    let pillText = "";
    let pillTone = "";
    if (!isScrubbing && hasSubtitles) {
      if (isManualPause) {
        pillText = qLen > 0 ? "已定格 (+" + String(qLen) + ")" : "已定格 · 点击继续";
        pillTone = "is-frozen";
      } else if (isHoverFreeze) {
        pillText = qLen > 0 ? "已定格 (+" + String(qLen) + ") · 移开继续" : "已定格 · 移开继续";
        pillTone = "is-frozen";
      } else if (qLen > 0) {
        pillText = "+" + String(qLen) + " 句缓冲";
        pillTone = "is-queued";
      }
    }

    dom.statePill.textContent = pillText;
    dom.statePill.classList.toggle("hidden", !pillText);
    dom.statePill.classList.toggle("is-frozen", pillTone === "is-frozen");
    dom.statePill.classList.toggle("is-queued", pillTone === "is-queued");

    dom.pill.classList.toggle("is-frozen", isManualPause || isHoverFreeze || isScrubbing);

    // Hide drag grip text whenever lock/scrub/freeze pill is occupying the left chrome lane
    const hasLeftBadge = state.locked || isScrubbing || Boolean(pillText);
    if (dom.dragGrip) {
      dom.dragGrip.classList.toggle("is-suppressed", hasLeftBadge);
    }
  }

  function renderOverlayContent(animateEnter) {
    renderStatusChrome();

    const hist = readingBuffer.history;
    if (hist.length === 0) {
      dom.pill.classList.add("is-idle");
      const stage = readingBuffer._idleStage;
      const msg = readingBuffer._idleMessage;
      if (stage === "loading_model" || stage === "downloading_model") {
        dom.zh.textContent = msg || "正在加载语音模型…";
      } else if (stage === "error") {
        dom.zh.textContent = msg || "实时翻译异常";
      } else if (state.running) {
        dom.zh.textContent = msg || "正在监听英文视频音频…";
      } else {
        dom.zh.textContent = "等待英文视频音频…";
      }
      dom.en.textContent = "";
      dom.en.classList.add("hidden");
      dom.prev.textContent = "";
      dom.prev.classList.add("hidden");
      dom.prev2.textContent = "";
      dom.prev2.classList.add("hidden");
      if (dom.historyStack) dom.historyStack.classList.add("hidden");
      return;
    }

    dom.pill.classList.remove("is-idle");

    const activeIdx = clamp(hist.length - 1 + state.scrubOffset, 0, hist.length - 1);
    const cur = hist[activeIdx];
    const prev1 = activeIdx >= 1 ? hist[activeIdx - 1] : null;
    const prev2 = activeIdx >= 2 ? hist[activeIdx - 2] : null;

    const curZh = cur.zh || cur.en;
    const curEn = cur.en && cur.en !== curZh ? cur.en : "";

    dom.zh.textContent = curZh;
    const renderKey = cur.id + "|" + String(activeIdx);
    if (animateEnter && renderKey !== state.lastRenderedCurrentKey) {
      state.lastRenderedCurrentKey = renderKey;
      triggerSmoothCueTransition();
    } else if (renderKey !== state.lastRenderedCurrentKey) {
      state.lastRenderedCurrentKey = renderKey;
    }

    dom.en.textContent = curEn;
    dom.en.classList.toggle("hidden", !state.showEnglish || !curEn);

    // 2-line / 3-line rolling history lines strictly above current cue
    const prev1Text = prev1 ? (prev1.zh || prev1.en) : "";
    const showPrev1 = state.lines >= 2 && Boolean(prev1Text);
    dom.prev.textContent = showPrev1 ? prev1Text : "";
    dom.prev.classList.toggle("hidden", !showPrev1);

    const prev2Text = prev2 ? (prev2.zh || prev2.en) : "";
    const showPrev2 = state.lines >= 3 && Boolean(prev2Text);
    dom.prev2.textContent = showPrev2 ? prev2Text : "";
    dom.prev2.classList.toggle("hidden", !showPrev2);

    if (dom.historyStack) {
      dom.historyStack.classList.toggle("hidden", !showPrev1 && !showPrev2);
    }
  }

  function persistOverlayPrefs(extraPatch) {
    const body = Object.assign(
      {
        overlay_font_size: state.fontSize,
        overlay_opacity: state.opacity,
        show_english: state.showEnglish,
        overlay_lines: state.lines,
        overlay_width: state.widthPx,
        overlay_locked: state.locked,
        reading_pace: state.pace,
      },
      extraPatch || {}
    );
    fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).catch(function () {});
  }

  function updateAudioIndicator(payload) {
    if (!dom.audioIndicator || !payload) return;
    const rms = Math.max(0, Number(payload.rms) || 0);
    const peak = Math.max(0, Number(payload.peak) || 0);
    const speaking = Boolean(payload.speaking || payload.voiced || rms >= 0.012);
    const energy = Math.min(1, Math.max(rms * 5.0, peak * 1.3));

    dom.audioIndicator.classList.toggle("is-live", state.running);
    dom.audioIndicator.classList.toggle("is-speaking", speaking);

    const weights = [0.6, 1.0, 0.85, 0.55];
    const bars = dom.audioIndicator.querySelectorAll(".ov-eq-bar");
    for (let i = 0; i < bars.length; i += 1) {
      const h = Math.round(4 + Math.min(1, energy * weights[i]) * 10);
      bars[i].style.height = String(Math.max(4, Math.min(14, h))) + "px";
    }
  }

  function resetAudioIndicator() {
    if (!dom.audioIndicator) return;
    dom.audioIndicator.classList.remove("is-live", "is-speaking");
    const bars = dom.audioIndicator.querySelectorAll(".ov-eq-bar");
    for (let i = 0; i < bars.length; i += 1) {
      bars[i].style.height = "4px";
    }
  }

  function handleSubtitleEvent(seg, isUpdateOnly) {
    if (!seg) return;
    if (seg.is_final === false || seg.is_draft_only === true) {
      // Strictly isolate live ASR drafts into dedicated bottom micro-line!
      updateDraftBar(seg);
      return;
    }

    // Finalized cue arrived: clear draft bar on any non-update finalized subtitle
    // (on Tier-2 retroactive merge, seg.id is the earlier cue ID while draftId is _next_id).
    const segId = seg.id !== undefined && seg.id !== null ? String(seg.id) : null;
    if (
      state.draftText &&
      (!isUpdateOnly || !state.draftId || !segId || state.draftId === segId)
    ) {
      clearDraftBar();
    }
    readingBuffer.ingestFinal(seg, isUpdateOnly);
  }

  function handleStatusEvent(stage, message, running) {
    state.running = Boolean(running);
    if (!state.running) {
      resetAudioIndicator();
      clearDraftBar();
    } else if (dom.audioIndicator) {
      dom.audioIndicator.classList.add("is-live");
    }
    readingBuffer.setIdleStatus(stage, message);
  }

  function applySettingsPayload(cfg) {
    if (!cfg) return;
    let timingChanged = false;
    if (cfg.overlay_font_size !== undefined) state.fontSize = Number(cfg.overlay_font_size);
    if (cfg.overlay_opacity !== undefined) state.opacity = Number(cfg.overlay_opacity);
    if (typeof cfg.show_english === "boolean") state.showEnglish = cfg.show_english;
    if (cfg.overlay_lines !== undefined) state.lines = normalizeLines(cfg.overlay_lines);
    if (cfg.overlay_width !== undefined) state.widthPx = Number(cfg.overlay_width) || 900;
    if (typeof cfg.overlay_locked === "boolean") {
      state.locked = cfg.overlay_locked;
      if (state.locked) state.hovered = false;
      timingChanged = true;
    }
    if (cfg.reading_pace !== undefined) {
      state.pace = normalizePace(cfg.reading_pace);
      timingChanged = true;
    }
    if (cfg.subtitle_mode !== undefined) {
      state.subtitleMode = String(cfg.subtitle_mode).toLowerCase() === "fast" ? "fast" : "steady";
    }
    if (cfg.min_hold_ms !== undefined && Number(cfg.min_hold_ms) > 0) {
      state.minHoldMs = Number(cfg.min_hold_ms);
      timingChanged = true;
    }
    applyVisualPrefs();
    if (timingChanged) {
      readingBuffer.onTimingConfigChanged();
    }
  }

  async function hydrateInitialState() {
    try {
      const cfgResp = await fetch("/api/settings");
      if (cfgResp.ok) {
        applySettingsPayload(await cfgResp.json());
      }
    } catch (_e) {}

    try {
      const histResp = await fetch("/api/live/history");
      if (histResp.ok) {
        const hist = await histResp.json();
        state.running = Boolean(hist.running);
        const segs = Array.isArray(hist.segments) ? hist.segments : [];
        readingBuffer.hydrateHistory(segs);
        readingBuffer.setIdleStatus(hist.stage, hist.message);
        if (state.running && dom.audioIndicator) {
          dom.audioIndicator.classList.add("is-live");
        }
      }
    } catch (_e) {}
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
        handleSubtitleEvent(payload, false);
      } else if (payload.type === "subtitle_update") {
        handleSubtitleEvent(payload, true);
      } else if (payload.type === "meter" || payload.type === "audio_level") {
        updateAudioIndicator(payload);
      } else if (payload.type === "status") {
        handleStatusEvent(payload.stage, payload.message, payload.running);
      } else if (payload.type === "settings") {
        applySettingsPayload(payload);
      } else if (payload.type === "clear") {
        clearDraftBar();
        readingBuffer.clear();
      }
    };

    es.onerror = function () {
      if (state.sse === es) {
        try {
          es.close();
        } catch (_e) {}
        state.sse = null;
      }
      if (!state.retryTimer) {
        state.retryTimer = window.setTimeout(function () {
          state.retryTimer = null;
          connectSSE();
        }, 2000);
      }
    };
  }

  function syncNativeOverlayGeometry(widthPx, lines) {
    if (!hasPyWebView()) return false;
    if (typeof window.pywebview.api.resize_overlay_preset === "function") {
      window.pywebview.api.resize_overlay_preset(widthPx, lines).catch(function () {});
      return true;
    }
    if (lines !== null && typeof window.pywebview.api.set_overlay_lines === "function") {
      window.pywebview.api.set_overlay_lines(lines).catch(function () {});
      return true;
    }
    if (widthPx !== null && typeof window.pywebview.api.set_overlay_width_preset === "function") {
      window.pywebview.api.set_overlay_width_preset(widthPx).catch(function () {});
      return true;
    }
    return false;
  }

  function bindEvents() {
    // Prevent toolbar / return-live clicks from initiating native drag
    dom.toolbar.addEventListener("mousedown", function (e) {
      e.stopPropagation();
    });
    dom.returnLiveBtn.addEventListener("mousedown", function (e) {
      e.stopPropagation();
    });

    // Hover-to-Freeze (unlocked mode): reading never gets yanked away while pointer hovers
    dom.pill.addEventListener("mouseenter", function () {
      if (state.locked) return;
      state.hovered = true;
      readingBuffer.onFreezeStateChanged();
    });

    dom.pill.addEventListener("mouseleave", function () {
      if (!state.hovered) return;
      state.hovered = false;
      readingBuffer.onFreezeStateChanged();
    });

    // Mouse-Wheel History Scrubbing (throttled cleanly for smooth trackpad & wheel scrolling)
    dom.pill.addEventListener(
      "wheel",
      function (e) {
        if (state.locked) return;
        const now = performance.now();
        if (now - state.lastWheelTs < 80) return;
        if (Math.abs(e.deltaY) < 4) return;
        state.lastWheelTs = now;
        e.preventDefault();
        if (e.deltaY < 0) {
          readingBuffer.scrub(-1);
        } else {
          readingBuffer.scrub(1);
        }
      },
      { passive: false }
    );

    // History navigation buttons & return-to-live pill
    dom.prevBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      readingBuffer.scrub(-1);
    });

    dom.nextBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      readingBuffer.scrub(1);
    });

    dom.returnLiveBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      readingBuffer.returnToLive();
    });

    dom.pauseBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      state.paused = !state.paused;
      if (!state.paused && state.scrubOffset < 0) {
        state.scrubOffset = 0;
      }
      readingBuffer.onFreezeStateChanged();
    });

    dom.paceBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      const idx = PACE_PRESETS.findIndex(function (p) { return p.key === state.pace; });
      const next = PACE_PRESETS[(idx + 1) % PACE_PRESETS.length];
      state.pace = next.key;
      applyVisualPrefs();
      readingBuffer.onTimingConfigChanged();
      persistOverlayPrefs({ reading_pace: state.pace });
    });

    dom.fontDec.addEventListener("click", function (e) {
      e.stopPropagation();
      state.fontSize = Math.max(16, state.fontSize - 2);
      applyVisualPrefs();
      persistOverlayPrefs();
    });

    dom.fontInc.addEventListener("click", function (e) {
      e.stopPropagation();
      state.fontSize = Math.min(34, state.fontSize + 2);
      applyVisualPrefs();
      persistOverlayPrefs();
    });

    dom.opacityBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      let nextIdx = 0;
      for (let i = 0; i < OPACITY_STEPS.length; i += 1) {
        if (Math.abs(state.opacity - OPACITY_STEPS[i]) < 0.05) {
          nextIdx = (i + 1) % OPACITY_STEPS.length;
          break;
        }
      }
      state.opacity = OPACITY_STEPS[nextIdx];
      applyVisualPrefs();
      persistOverlayPrefs();
    });

    dom.bilingualBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      state.showEnglish = !state.showEnglish;
      applyVisualPrefs();
      persistOverlayPrefs();
    });

    dom.linesBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      // Cycle 1行 -> 2行 -> 3行 -> 1行
      state.lines = state.lines >= 3 ? 1 : state.lines + 1;
      applyVisualPrefs();
      if (!syncNativeOverlayGeometry(null, state.lines)) {
        persistOverlayPrefs({ overlay_lines: state.lines });
      }
    });

    dom.widthBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      const cur = findWidthPreset(state.widthPx);
      const curIdx = WIDTH_PRESETS.indexOf(cur);
      const next = WIDTH_PRESETS[(curIdx + 1) % WIDTH_PRESETS.length];
      state.widthPx = next.px;
      applyVisualPrefs();
      if (!syncNativeOverlayGeometry(next.px, null)) {
        persistOverlayPrefs({ overlay_width: next.px });
      }
    });

    dom.lockBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      const nextLocked = !state.locked;
      state.locked = nextLocked;
      if (nextLocked) {
        state.hovered = false;
      }
      applyVisualPrefs();
      readingBuffer.onFreezeStateChanged();
      if (hasPyWebView() && typeof window.pywebview.api.set_overlay_click_through === "function") {
        window.pywebview.api.set_overlay_click_through(nextLocked).catch(function () {});
      } else {
        persistOverlayPrefs({ overlay_locked: nextLocked });
      }
    });

    dom.closeBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      if (hasPyWebView() && typeof window.pywebview.api.toggle_overlay === "function") {
        window.pywebview.api.toggle_overlay(false);
      } else {
        window.close();
      }
    });

    // Keyboard shortcuts when overlay window has focus
    document.addEventListener("keydown", function (e) {
      if (e.key === "ArrowUp") {
        e.preventDefault();
        readingBuffer.scrub(-1);
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        readingBuffer.scrub(1);
      } else if (e.key === " " && !e.target.closest("button")) {
        e.preventDefault();
        state.paused = !state.paused;
        if (!state.paused && state.scrubOffset < 0) {
          state.scrubOffset = 0;
        }
        readingBuffer.onFreezeStateChanged();
      } else if (e.key === "Escape" && state.scrubOffset < 0) {
        e.preventDefault();
        readingBuffer.returnToLive();
      }
    });

    // Global Win32 hotkey dispatch (Alt+Shift+Up / Alt+Shift+Down — works even in click-through locked mode!)
    window.addEventListener("clipatlas-overlay-history", function (e) {
      if (!e || !e.detail) return;
      const dir = String(e.detail.direction || "").toLowerCase();
      if (dir === "prev" || dir === "up") {
        readingBuffer.scrub(-1);
      } else if (dir === "next" || dir === "down") {
        readingBuffer.scrub(1);
      } else if (dir === "live") {
        readingBuffer.returnToLive();
      }
    });

    // Sync lock/width/lines changes triggered by global hotkeys or main window
    window.addEventListener("clipatlas-overlay-state", function (e) {
      if (!e || !e.detail) return;
      if (typeof e.detail.locked === "boolean") {
        state.locked = e.detail.locked;
        if (state.locked) state.hovered = false;
      }
      if (typeof e.detail.width_px === "number") state.widthPx = e.detail.width_px;
      if (typeof e.detail.lines === "number") state.lines = normalizeLines(e.detail.lines);
      applyVisualPrefs();
      readingBuffer.onFreezeStateChanged();
    });
  }

  function init() {
    applyVisualPrefs();
    bindEvents();
    hydrateInitialState().finally(function () {
      connectSSE();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
