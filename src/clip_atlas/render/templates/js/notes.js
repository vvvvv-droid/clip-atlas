"use strict";

((CA) => {
  const MAX_STARRED = 5000, MAX_NOTE_LEN = 1000;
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
    if (raw.notes && typeof raw.notes === "object" && !Array.isArray(raw.notes)) {
      const notes = {};
      const keys = Object.keys(raw.notes);
      let kept = 0;
      for (let i = 0; i < keys.length && kept < MAX_STARRED; i += 1) {
        const num = Number(keys[i]);
        const val = typeof raw.notes[keys[i]] === "string" ? raw.notes[keys[i]].trim() : "";
        if (Number.isInteger(num) && num >= 0 && val) {
          notes[String(num)] = val.slice(0, MAX_NOTE_LEN);
          kept += 1;
        }
      }
      if (kept > 0) clean.notes = notes;
    }
    return clean;
  }

  function readEmbeddedNotes() {
    if (typeof document === "undefined") return { stars: [] };
    const node = document.getElementById("atlas-user-notes");
    if (!node || !node.textContent) return { stars: [] };
    try { return sanitizeNotesPayload(JSON.parse(node.textContent)); } catch (_err) { return { stars: [] }; }
  }

  function computeEmbeddedSig(state) {
    const list = state && Array.isArray(state.stars) ? state.stars.slice().sort((a, b) => a - b) : [];
    const base = list.join(",");
    if (!state || !state.notes) return base;
    const keys = Object.keys(state.notes).sort((a, b) => Number(a) - Number(b));
    if (keys.length === 0) return base;
    return base + "|" + keys.map((k) => k + ":" + state.notes[k]).join("\n");
  }

  function hasAnyData(state) {
    return Boolean(state && (state.stars.length > 0 || (state.notes && Object.keys(state.notes).length > 0)));
  }

  function resolveStoredPayload(parsedRaw, fallbackState, currentEmbeddedSig) {
    const saved = sanitizeNotesPayload(parsedRaw);
    const savedSig = parsedRaw && typeof parsedRaw.embeddedSig === "string" ? parsedRaw.embeddedSig : null;
    if (!hasAnyData(saved) && hasAnyData(fallbackState) && savedSig !== currentEmbeddedSig) return fallbackState;
    return saved;
  }

  function readSavedNotes(key, fallbackState, currentEmbeddedSig) {
    let rawSaved = null;
    try {
      if (typeof window === "undefined" || !window.localStorage) throw new Error("localStorage unavailable");
      rawSaved = window.localStorage.getItem(key);
    } catch (_err) {
      showDegradedBanner();
      const mem = memoryStore.get(key);
      return mem ? resolveStoredPayload(mem, fallbackState, currentEmbeddedSig) : fallbackState;
    }
    if (!rawSaved) return fallbackState;
    try { return resolveStoredPayload(JSON.parse(rawSaved), fallbackState, currentEmbeddedSig); } catch (_err) { return fallbackState; }
  }

  function escapeEmbeddedJson(jsonStr) {
    return jsonStr
      .replace(/&/g, "\\u0026").replace(/</g, "\\u003c").replace(/>/g, "\\u003e")
      .replace(/\u2028/g, "\\u2028").replace(/\u2029/g, "\\u2029");
  }

  function stripInjectedExternalNodes(clone) {
    const extNodes = clone.querySelectorAll("script[src], link[href], iframe, embed, object, base");
    for (let i = 0; i < extNodes.length; i += 1) { if (extNodes[i].parentNode) extNodes[i].parentNode.removeChild(extNodes[i]); }
    const styles = clone.querySelectorAll("style");
    for (let i = 1; i < styles.length; i += 1) { if (styles[i].parentNode) styles[i].parentNode.removeChild(styles[i]); }
    const scripts = clone.querySelectorAll("script");
    for (let i = 0; i < scripts.length; i += 1) {
      const s = scripts[i], isAtlasJson = s.type === "application/json" && (s.id === "atlas-data" || s.id === "atlas-user-notes");
      if (!isAtlasJson && !(s.textContent || "").trimStart().startsWith('"use strict";') && s.parentNode) s.parentNode.removeChild(s);
    }
  }

  function buildCleanExportHtml(safeJson) {
    const root = document.documentElement;
    if (!root || typeof root.cloneNode !== "function") return "";
    const clone = root.cloneNode(true);
    stripInjectedExternalNodes(clone);
    clone.removeAttribute("data-theme"); clone.removeAttribute("data-mode"); clone.removeAttribute("data-lang");
    const notesNode = clone.querySelector("#atlas-user-notes");
    if (notesNode) notesNode.textContent = safeJson;
    const clearIds = ["drop-zone", "chapter-list", "chapter-preview", "keyframe-wall", "cue-list", "search-stats", "doc-meta", "storage-banner"];
    for (let i = 0; i < clearIds.length; i += 1) {
      const el = clone.querySelector("#" + clearIds[i]);
      if (el) while (el.firstChild) el.removeChild(el.firstChild);
    }
    const statusEl = clone.querySelector("#player-status");
    if (statusEl) statusEl.textContent = "拖拽本地音视频文件到此处即可页内精准播放与跳转";
    const hideIds = ["player-controls", "chapter-preview", "keyframe-wall", "load-more-btn", "storage-banner", "fs-picker-btn", "toggle-lang-btn"];
    for (let i = 0; i < hideIds.length; i += 1) {
      const el = clone.querySelector("#" + hideIds[i]);
      if (el && el.classList) el.classList.add("hidden");
    }
    const resetOff = ["toggle-stars-btn", "toggle-wall-btn", "toggle-mode-btn", "toggle-lang-btn", "toggle-theme-btn"];
    for (let i = 0; i < resetOff.length; i += 1) {
      const el = clone.querySelector("#" + resetOff[i]);
      if (el && el.classList) el.classList.remove("active");
    }
    const followBtn = clone.querySelector("#toggle-follow-btn");
    if (followBtn && followBtn.classList) followBtn.classList.add("active");
    const prog = clone.querySelector("#reading-progress");
    if (prog && prog.style) prog.style.width = "0%";
    const inputIds = ["search-input", "file-input", "dir-input"];
    for (let i = 0; i < inputIds.length; i += 1) {
      const el = clone.querySelector("#" + inputIds[i]);
      if (el) el.removeAttribute("value");
    }
    return "<!DOCTYPE html>\n" + clone.outerHTML;
  }

  function exportAnnotatedHtml(notesStore, filename) {
    const payload = notesStore && typeof notesStore.getPayload === "function" ? notesStore.getPayload() : { stars: [] };
    const safeJson = escapeEmbeddedJson(JSON.stringify(payload));
    if (typeof document === "undefined") return safeJson;
    const liveNode = document.getElementById("atlas-user-notes");
    if (liveNode) liveNode.textContent = safeJson;
    const htmlStr = buildCleanExportHtml(safeJson);
    if (htmlStr && typeof Blob !== "undefined" && typeof URL !== "undefined" && URL.createObjectURL) {
      const blob = new Blob([htmlStr], { type: "text/html;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url; link.download = filename || "clip-atlas-notes.html";
      document.body.appendChild(link); link.click(); document.body.removeChild(link);
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    }
    return safeJson;
  }

  function formatTs(ms) {
    const sec = Math.max(0, Math.floor((ms || 0) / 1000));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const mm = String(m).padStart(2, "0"), ss = String(s).padStart(2, "0");
    return h > 0 ? String(h) + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function buildMarkdownSummary(doc, notesStore) {
    const lines = ["# " + (doc.title || "clip-atlas"), ""];
    const chapters = doc.chapters || [], cues = doc.cues || [];
    const chMap = new Map(chapters.map((c) => [c.id, c]));
    const picked = cues.filter((c) => notesStore && (notesStore.isStarred(c.id) || notesStore.hasNote(c.id)));
    if (picked.length === 0) {
      lines.push("## 章节目录");
      chapters.forEach((ch) => lines.push("- **[" + formatTs(ch.start_ms) + "]** " + ch.title));
      return lines.join("\n");
    }
    let lastCh = null;
    picked.forEach((cue) => {
      if (cue.chapter_id !== lastCh) {
        lastCh = cue.chapter_id;
        const ch = chMap.get(cue.chapter_id);
        lines.push("## " + (ch ? "[" + formatTs(ch.start_ms) + "] " + ch.title : "摘要"), "");
      }
      const mark = notesStore.isStarred(cue.id) ? "★ " : "";
      lines.push("- " + mark + "**[" + formatTs(cue.start_ms) + "]** " + cue.text_primary);
      if (cue.text_secondary) lines.push("  " + cue.text_secondary);
      const note = notesStore.getNote(cue.id);
      if (note) lines.push("  > 批注：" + note);
    });
    return lines.join("\n");
  }

  function createNotesStore(docId) {
    const key = "clip_atlas::" + String(docId || "unknown") + "::notes";
    const embedded = readEmbeddedNotes();
    const currentEmbeddedSig = computeEmbeddedSig(embedded);
    const state = readSavedNotes(key, embedded, currentEmbeddedSig);
    const starSet = new Set(state.stars);
    const noteMap = new Map();
    if (state.notes) Object.keys(state.notes).forEach((k) => noteMap.set(Number(k), state.notes[k]));

    function getPayload() {
      const out = { stars: Array.from(starSet) };
      if (noteMap.size > 0) {
        const obj = {};
        noteMap.forEach((v, k) => { obj[String(k)] = v; });
        out.notes = obj;
      }
      return out;
    }

    function persist() {
      const payload = getPayload();
      const stored = Object.assign({ embeddedSig: currentEmbeddedSig }, payload);
      memoryStore.set(key, stored);
      try {
        if (typeof window === "undefined" || !window.localStorage) throw new Error("localStorage unavailable");
        window.localStorage.setItem(key, JSON.stringify(stored));
      } catch (_err) { showDegradedBanner(); }
    }

    function isStarred(cueId) { return starSet.has(cueId); }
    function toggleStar(cueId) {
      if (starSet.has(cueId)) starSet.delete(cueId);
      else if (starSet.size < MAX_STARRED) starSet.add(cueId);
      persist();
      return starSet.has(cueId);
    }
    function getNote(cueId) { return noteMap.get(cueId) || ""; }
    function hasNote(cueId) { return noteMap.has(cueId); }
    function setNote(cueId, text) {
      const trimmed = typeof text === "string" ? text.trim().slice(0, MAX_NOTE_LEN) : "";
      if (trimmed) { if (noteMap.size < MAX_STARRED || noteMap.has(cueId)) noteMap.set(cueId, trimmed); }
      else noteMap.delete(cueId);
      persist();
      return noteMap.get(cueId) || "";
    }
    return { isStarred, toggleStar, getNote, hasNote, setNote, getPayload, key };
  }

  CA.notes = { createNotesStore, sanitizeNotesPayload, exportAnnotatedHtml, buildMarkdownSummary };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
