"use strict";

((CA) => {
  let mediaEl = null, objectUrl = null, docRef = null, currentRate = 1.0, onTimeUpdateCb = null;
  let rafScheduled = false, pendingSeekSec = null, seekListenerBound = false, matchSeq = 0, globalsBound = false;

  function formatTimestamp(ms) {
    if (!Number.isFinite(ms) || ms <= 0) return "00:00";
    const totalSec = Math.floor(ms / 1000);
    const hrs = Math.floor(totalSec / 3600), mins = Math.floor((totalSec % 3600) / 60), secs = totalSec % 60;
    const mm = String(mins).padStart(2, "0"), ss = String(secs).padStart(2, "0");
    return hrs > 0 ? String(hrs) + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function safePlay(el, onFail) {
    if (!el || typeof el.play !== "function") return;
    const p = el.play();
    if (p && typeof p.catch === "function") p.catch(onFail || (() => {}));
  }

  function buildExternalJumpUrl(sourceUrl, ms) {
    if (!sourceUrl || !/^https?:\/\//i.test(sourceUrl)) return null;
    const sec = Math.max(0, Math.floor(ms / 1000));
    try {
      const parsed = new URL(sourceUrl);
      parsed.searchParams.set("t", String(sec));
      return parsed.toString();
    } catch (_err) { return null; }
  }

  function updateStatus(text) {
    const el = document.getElementById("player-status");
    if (el) el.textContent = text;
  }

  function syncPlayLabel() {
    const btn = document.getElementById("play-pause-btn");
    if (btn && mediaEl) btn.textContent = mediaEl.paused ? "播放" : "暂停";
  }

  function notifyTime(ms) {
    if (typeof onTimeUpdateCb === "function") onTimeUpdateCb(Math.max(0, Math.round(ms)));
  }

  function handleMediaTimeUpdate() {
    if (!mediaEl || typeof onTimeUpdateCb !== "function" || rafScheduled) return;
    const emit = () => {
      rafScheduled = false;
      if (mediaEl) notifyTime(mediaEl.currentTime * 1000);
    };
    if (typeof requestAnimationFrame === "function") { rafScheduled = true; requestAnimationFrame(emit); }
    else emit();
  }

  function mountLocalFile(file) {
    const stage = document.getElementById("drop-zone");
    const controls = document.getElementById("player-controls");
    if (!stage || !docRef) return;
    if (mediaEl) {
      const prevEl = mediaEl;
      mediaEl = null;
      prevEl.removeEventListener("timeupdate", handleMediaTimeUpdate);
      prevEl.removeEventListener("seeked", handleMediaTimeUpdate);
      prevEl.removeEventListener("play", syncPlayLabel);
      prevEl.removeEventListener("pause", syncPlayLabel);
      if (typeof prevEl.pause === "function") prevEl.pause();
      if (typeof prevEl.removeAttribute === "function") prevEl.removeAttribute("src");
      if (typeof prevEl.load === "function") prevEl.load();
    }
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = URL.createObjectURL(file);
    const ft = file.type || "";
    const isAudio = ft.startsWith("video/") ? false : ft.startsWith("audio/") ? true : docRef.source_kind === "local_audio";
    const el = document.createElement(isAudio ? "audio" : "video");
    mediaEl = el;
    el.className = "media-el"; el.controls = true; el.src = objectUrl; el.playbackRate = currentRate;
    rafScheduled = false; pendingSeekSec = null; seekListenerBound = false;
    el.addEventListener("timeupdate", handleMediaTimeUpdate);
    el.addEventListener("seeked", handleMediaTimeUpdate);
    el.addEventListener("play", syncPlayLabel);
    el.addEventListener("pause", syncPlayLabel);
    el.addEventListener("error", () => { if (mediaEl === el) updateStatus("无法解码该媒体文件，请确认浏览器支持该格式。"); });
    while (stage.firstChild) stage.removeChild(stage.firstChild);
    stage.appendChild(el);
    if (controls) controls.classList.remove("hidden");
    const badge = document.getElementById("rate-display");
    if (badge) badge.textContent = currentRate.toFixed(2) + "x";
    syncPlayLabel();
    updateStatus("已挂载本地媒体: " + (file.name || "media"));
  }

  async function matchFileList(fileList) {
    if (!docRef || !fileList || fileList.length === 0) return;
    const seq = (matchSeq += 1);
    const targetFp = docRef.fingerprint || {};
    const targetName = docRef.media_filename || "";
    const files = Array.from(fileList);
    for (let i = 0; i < files.length; i += 1) {
      if (seq !== matchSeq) return;
      const f = files[i];
      if (targetFp.file_size > 0 && f.size !== targetFp.file_size) continue;
      if (targetFp.edge_fnv1a_hex && CA.fingerprint) {
        try {
          const computed = await CA.fingerprint.computeFileFingerprint(f);
          if (seq !== matchSeq) return;
          if (computed.edge_fnv1a_hex === targetFp.edge_fnv1a_hex) { mountLocalFile(f); return; }
        } catch (_err) { continue; }
      } else if (targetName && f.name === targetName) { mountLocalFile(f); return; }
    }
    if (seq !== matchSeq) return;
    if (files.length === 1) { mountLocalFile(files[0]); return; }
    updateStatus("未在所选目录中匹配到相同指纹的媒体文件，可直接拖入单个媒体文件。");
  }

  function seekTo(ms) {
    const safeMs = Number.isFinite(ms) ? Math.max(0, ms) : 0;
    notifyTime(safeMs);
    if (mediaEl) {
      pendingSeekSec = safeMs / 1000;
      const applySeek = () => {
        seekListenerBound = false;
        if (!mediaEl || pendingSeekSec === null) return;
        const sec = Number.isFinite(mediaEl.duration) ? Math.min(mediaEl.duration, pendingSeekSec) : pendingSeekSec;
        pendingSeekSec = null;
        mediaEl.currentTime = Math.max(0, sec);
        safePlay(mediaEl, () => updateStatus("已跳转到 " + formatTimestamp(sec * 1000) + "，请点击播放按钮继续。"));
      };
      if (mediaEl.readyState >= 1) applySeek();
      else if (!seekListenerBound) { seekListenerBound = true; mediaEl.addEventListener("loadedmetadata", applySeek, { once: true }); }
      return;
    }
    if (docRef && docRef.source_url) {
      const url = buildExternalJumpUrl(docRef.source_url, safeMs);
      if (url) { window.open(url, "_blank", "noopener,noreferrer"); return; }
    }
    updateStatus("已定位到 " + formatTimestamp(safeMs) + "（拖入本地媒体文件即可页内直接播放）。");
  }

  function jumpBy(deltaSec) {
    if (!mediaEl) return;
    const next = Math.max(0, mediaEl.currentTime + deltaSec);
    mediaEl.currentTime = Number.isFinite(mediaEl.duration) ? Math.min(mediaEl.duration, next) : next;
  }

  function togglePlay() {
    if (!mediaEl) return;
    if (mediaEl.paused) safePlay(mediaEl); else mediaEl.pause();
  }

  function changeRate(delta) {
    if (!mediaEl) return;
    currentRate = Math.min(2.5, Math.max(0.75, Math.round((currentRate + delta) * 100) / 100));
    mediaEl.playbackRate = currentRate;
    const badge = document.getElementById("rate-display");
    if (badge) badge.textContent = currentRate.toFixed(2) + "x";
  }

  function renderUnmountedCover() {
    const stage = document.getElementById("drop-zone");
    if (!stage || !docRef) return;
    if (docRef.keyframes && docRef.keyframes.length > 0) {
      const img = document.createElement("img");
      img.className = "cover-img"; img.src = docRef.keyframes[0].webp_base64; img.alt = docRef.title || "Video cover";
      stage.insertBefore(img, stage.firstChild);
    }
    const isFileProto = window.location && window.location.protocol === "file:";
    if (docRef.source_url && isFileProto) updateStatus("当前处于 file:// 模式：点击任意句子可跳转原网页时间戳，或拖入本地视频升级为页内播放。");
    else if (docRef.media_filename) updateStatus("拖入本地媒体文件 (" + docRef.media_filename + ") 到此处即可精准秒跳播放。");
  }

  function handleKeydown(ev) {
    const tgt = ev.target;
    const isEditing = tgt && (/INPUT|TEXTAREA|SELECT/.test(tgt.tagName || "") || tgt.isContentEditable);
    if (ev.key === "Escape" && tgt && (tgt.id === "search-input" || tgt.classList.contains("cue-note-input"))) { tgt.blur(); return; }
    if (isEditing || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (ev.key === "/") {
      const searchEl = document.getElementById("search-input");
      if (searchEl) { ev.preventDefault(); searchEl.focus(); }
      return;
    }
    if (!mediaEl) return;
    if (ev.code === "Space" || ev.key === "k" || ev.key === "K") { ev.preventDefault(); togglePlay(); }
    else if (ev.key === "j" || ev.key === "J") jumpBy(-5);
    else if (ev.key === "l" || ev.key === "L") jumpBy(5);
    else if (ev.key === "[") changeRate(-0.25);
    else if (ev.key === "]") changeRate(0.25);
  }

  function bindFilePickers() {
    const fileInput = document.getElementById("file-input"), dirInput = document.getElementById("dir-input"), dropZone = document.getElementById("drop-zone");
    if (fileInput) fileInput.addEventListener("change", (ev) => {
      if (ev.target && ev.target.files && ev.target.files[0]) mountLocalFile(ev.target.files[0]);
      if (ev.target) ev.target.value = "";
    });
    if (dirInput) dirInput.addEventListener("change", (ev) => {
      if (ev.target && ev.target.files) matchFileList(ev.target.files);
      if (ev.target) ev.target.value = "";
    });
    if (dropZone) {
      dropZone.addEventListener("dragover", (ev) => { ev.preventDefault(); dropZone.classList.add("dragover"); });
      dropZone.addEventListener("dragleave", () => dropZone.classList.remove("dragover"));
      dropZone.addEventListener("drop", (ev) => {
        ev.preventDefault(); dropZone.classList.remove("dragover");
        if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length > 0) matchFileList(ev.dataTransfer.files);
      });
    }
  }

  function bindDirectoryAndRateControls() {
    const fsBtn = document.getElementById("fs-picker-btn");
    if (fsBtn && window.isSecureContext && "showDirectoryPicker" in window) {
      fsBtn.classList.remove("hidden");
      fsBtn.addEventListener("click", async () => {
        try {
          const handle = await window.showDirectoryPicker();
          const collected = [];
          for await (const entry of handle.values()) { if (entry.kind === "file") collected.push(await entry.getFile()); }
          await matchFileList(collected);
        } catch (_err) { updateStatus("已取消目录选择或浏览器拒绝权限。"); }
      });
    }
    const backBtn = document.getElementById("seek-back-btn"), playBtn = document.getElementById("play-pause-btn"), fwdBtn = document.getElementById("seek-fwd-btn");
    const downBtn = document.getElementById("rate-down-btn"), upBtn = document.getElementById("rate-up-btn");
    if (backBtn) backBtn.addEventListener("click", () => jumpBy(-5));
    if (playBtn) playBtn.addEventListener("click", togglePlay);
    if (fwdBtn) fwdBtn.addEventListener("click", () => jumpBy(5));
    if (downBtn) downBtn.addEventListener("click", () => changeRate(-0.25));
    if (upBtn) upBtn.addEventListener("click", () => changeRate(0.25));
  }

  function initPlayer(doc, onTimeUpdate) {
    docRef = doc;
    onTimeUpdateCb = typeof onTimeUpdate === "function" ? onTimeUpdate : null;
    renderUnmountedCover(); bindFilePickers(); bindDirectoryAndRateControls();
    if (!globalsBound) {
      globalsBound = true;
      document.addEventListener("keydown", handleKeydown);
      if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
        window.addEventListener("beforeunload", () => { if (objectUrl) URL.revokeObjectURL(objectUrl); });
      }
    }
  }

  CA.player = { formatTimestamp, buildExternalJumpUrl, initPlayer, seekTo, updateStatus };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
