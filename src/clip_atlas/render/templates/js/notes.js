"use strict";

((CA) => {
  const MAX_STARRED = 5000;
  const memoryStore = new Map();
  let storageDegraded = false;

  function showDegradedBanner() {
    if (storageDegraded) {
      return;
    }
    storageDegraded = true;
    const banner = document.getElementById("storage-banner");
    if (banner) {
      banner.textContent = "当前浏览器限制本地存储，已自动切换为内存模式（导出 HTML 可保存批注）。";
      banner.classList.remove("hidden");
    }
  }

  function sanitizeNotesPayload(raw) {
    const clean = { stars: [] };
    if (!raw || typeof raw !== "object") {
      return clean;
    }
    if (Array.isArray(raw.stars)) {
      const unique = new Set();
      for (let i = 0; i < raw.stars.length && unique.size < MAX_STARRED; i += 1) {
        const val = raw.stars[i];
        if (Number.isInteger(val) && val >= 0) {
          unique.add(val);
        }
      }
      clean.stars = Array.from(unique);
    }
    return clean;
  }

  function readEmbeddedNotes() {
    const node = document.getElementById("atlas-user-notes");
    if (!node || !node.textContent) {
      return { stars: [] };
    }
    try {
      return sanitizeNotesPayload(JSON.parse(node.textContent));
    } catch (_err) {
      return { stars: [] };
    }
  }

  function createNotesStore(docId) {
    const key = "clip_atlas::" + String(docId || "unknown") + "::notes";
    let state = readEmbeddedNotes();

    try {
      const saved = window.localStorage.getItem(key);
      if (saved) {
        state = sanitizeNotesPayload(JSON.parse(saved));
      }
    } catch (_err) {
      showDegradedBanner();
      const mem = memoryStore.get(key);
      if (mem) {
        state = sanitizeNotesPayload(mem);
      }
    }

    const starSet = new Set(state.stars);

    function persist() {
      const payload = { stars: Array.from(starSet) };
      memoryStore.set(key, payload);
      try {
        window.localStorage.setItem(key, JSON.stringify(payload));
      } catch (_err) {
        showDegradedBanner();
      }
    }

    function isStarred(cueId) {
      return starSet.has(cueId);
    }

    function toggleStar(cueId) {
      if (starSet.has(cueId)) {
        starSet.delete(cueId);
      } else if (starSet.size < MAX_STARRED) {
        starSet.add(cueId);
      }
      persist();
      return starSet.has(cueId);
    }

    return { isStarred, toggleStar, key };
  }

  CA.notes = { createNotesStore, sanitizeNotesPayload };
})(window.ClipAtlas = window.ClipAtlas || {});
