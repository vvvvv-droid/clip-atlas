"use strict";

((CA) => {
  const MAX_STARRED = 5000;
  const memoryStore = new Map();
  let storageDegraded = false;

  function showDegradedBanner() {
    if (storageDegraded || typeof document === "undefined") return;
    storageDegraded = true;
    const banner = document.getElementById("storage-banner");
    if (banner) {
      banner.textContent = "当前浏览器限制本地存储，已自动切换为内存模式（点击“导出批注”可保存 HTML）。";
      banner.classList.remove("hidden");
    }
  }

  function sanitizeNotesPayload(raw) {
    const clean = { stars: [] };
    if (!raw || typeof raw !== "object") return clean;
    if (Array.isArray(raw.stars)) {
      const unique = new Set();
      for (let i = 0; i < raw.stars.length && unique.size < MAX_STARRED; i += 1) {
        const val = raw.stars[i];
        if (Number.isInteger(val) && val >= 0) unique.add(val);
      }
      clean.stars = Array.from(unique);
    }
    return clean;
  }

  function readEmbeddedNotes() {
    if (typeof document === "undefined") return { stars: [] };
    const node = document.getElementById("atlas-user-notes");
    if (!node || !node.textContent) return { stars: [] };
    try {
      return sanitizeNotesPayload(JSON.parse(node.textContent));
    } catch (_err) {
      return { stars: [] };
    }
  }

  function computeEmbeddedSig(state) {
    const list = state && Array.isArray(state.stars) ? state.stars.slice().sort((a, b) => a - b) : [];
    return list.join(",");
  }

  function resolveStoredPayload(parsedRaw, fallbackState, currentEmbeddedSig) {
    const saved = sanitizeNotesPayload(parsedRaw);
    const savedSig = parsedRaw && typeof parsedRaw.embeddedSig === "string" ? parsedRaw.embeddedSig : null;
    if (saved.stars.length === 0 && fallbackState.stars.length > 0 && savedSig !== currentEmbeddedSig) {
      return fallbackState;
    }
    return saved;
  }

  function readSavedNotes(key, fallbackState, currentEmbeddedSig) {
    let rawSaved = null;
    try {
      if (typeof window === "undefined" || !window.localStorage) {
        throw new Error("localStorage unavailable");
      }
      rawSaved = window.localStorage.getItem(key);
    } catch (_err) {
      showDegradedBanner();
      const mem = memoryStore.get(key);
      return mem ? resolveStoredPayload(mem, fallbackState, currentEmbeddedSig) : fallbackState;
    }
    if (!rawSaved) return fallbackState;
    try {
      return resolveStoredPayload(JSON.parse(rawSaved), fallbackState, currentEmbeddedSig);
    } catch (_err) {
      return fallbackState;
    }
  }

  function escapeEmbeddedJson(jsonStr) {
    return jsonStr
      .replace(/&/g, "\\u0026")
      .replace(/</g, "\\u003c")
      .replace(/>/g, "\\u003e")
      .replace(/\u2028/g, "\\u2028")
      .replace(/\u2029/g, "\\u2029");
  }

  function stripInjectedExternalNodes(clone) {
    const extNodes = clone.querySelectorAll("script[src], link[href], iframe");
    for (let i = 0; i < extNodes.length; i += 1) {
      const node = extNodes[i];
      if (node.parentNode) node.parentNode.removeChild(node);
    }
    const scripts = clone.querySelectorAll("script");
    for (let i = 0; i < scripts.length; i += 1) {
      const s = scripts[i];
      if (s.type === "application/json") continue;
      if (!(s.textContent || "").trimStart().startsWith('"use strict";') && s.parentNode) {
        s.parentNode.removeChild(s);
      }
    }
  }

  function buildCleanExportHtml(safeJson) {
    const root = document.documentElement;
    if (!root || typeof root.cloneNode !== "function") return "";
    const clone = root.cloneNode(true);
    stripInjectedExternalNodes(clone);
    const notesNode = clone.querySelector("#atlas-user-notes");
    if (notesNode) notesNode.textContent = safeJson;
    const clearIds = [
      "drop-zone", "chapter-list", "keyframe-wall", "cue-list",
      "search-stats", "doc-meta", "storage-banner",
    ];
    for (let i = 0; i < clearIds.length; i += 1) {
      const el = clone.querySelector("#" + clearIds[i]);
      if (el) while (el.firstChild) el.removeChild(el.firstChild);
    }
    const statusEl = clone.querySelector("#player-status");
    if (statusEl) statusEl.textContent = "拖拽本地音视频文件到此处即可页内精准播放与跳转";
    const hideIds = [
      "player-controls", "keyframe-wall", "load-more-btn", "storage-banner", "fs-picker-btn",
    ];
    for (let i = 0; i < hideIds.length; i += 1) {
      const el = clone.querySelector("#" + hideIds[i]);
      if (el && el.classList) el.classList.add("hidden");
    }
    const resetOff = ["toggle-stars-btn", "toggle-wall-btn"];
    for (let i = 0; i < resetOff.length; i += 1) {
      const el = clone.querySelector("#" + resetOff[i]);
      if (el && el.classList) el.classList.remove("active");
    }
    const followBtn = clone.querySelector("#toggle-follow-btn");
    if (followBtn && followBtn.classList) followBtn.classList.add("active");
    const inputIds = ["search-input", "file-input", "dir-input"];
    for (let i = 0; i < inputIds.length; i += 1) {
      const el = clone.querySelector("#" + inputIds[i]);
      if (el) el.removeAttribute("value");
    }
    return "<!DOCTYPE html>\n" + clone.outerHTML;
  }

  function exportAnnotatedHtml(notesStore, filename) {
    const payload = notesStore && typeof notesStore.getPayload === "function"
      ? notesStore.getPayload()
      : { stars: [] };
    const safeJson = escapeEmbeddedJson(JSON.stringify(payload));
    if (typeof document === "undefined") return safeJson;
    const liveNode = document.getElementById("atlas-user-notes");
    if (liveNode) liveNode.textContent = safeJson;
    const htmlStr = buildCleanExportHtml(safeJson);
    if (htmlStr && typeof Blob !== "undefined" && typeof URL !== "undefined" && URL.createObjectURL) {
      const blob = new Blob([htmlStr], { type: "text/html;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename || "clip-atlas-notes.html";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    }
    return safeJson;
  }

  function createNotesStore(docId) {
    const key = "clip_atlas::" + String(docId || "unknown") + "::notes";
    const embedded = readEmbeddedNotes();
    const currentEmbeddedSig = computeEmbeddedSig(embedded);
    const state = readSavedNotes(key, embedded, currentEmbeddedSig);
    const starSet = new Set(state.stars);

    function getPayload() {
      return { stars: Array.from(starSet) };
    }

    function persist() {
      const stored = { stars: Array.from(starSet), embeddedSig: currentEmbeddedSig };
      memoryStore.set(key, stored);
      try {
        if (typeof window === "undefined" || !window.localStorage) {
          throw new Error("localStorage unavailable");
        }
        window.localStorage.setItem(key, JSON.stringify(stored));
      } catch (_err) {
        showDegradedBanner();
      }
    }

    function isStarred(cueId) { return starSet.has(cueId); }

    function toggleStar(cueId) {
      if (starSet.has(cueId)) starSet.delete(cueId);
      else if (starSet.size < MAX_STARRED) starSet.add(cueId);
      persist();
      return starSet.has(cueId);
    }

    return { isStarred, toggleStar, getPayload, key };
  }

  CA.notes = { createNotesStore, sanitizeNotesPayload, exportAnnotatedHtml };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
