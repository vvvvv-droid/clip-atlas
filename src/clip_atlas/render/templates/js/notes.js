"use strict";

((CA) => {
  const MAX_STARRED = 5000;
  const memoryStore = new Map();
  let storageDegraded = false;

  function showDegradedBanner() {
    if (storageDegraded || typeof document === "undefined") {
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
    if (typeof document === "undefined") {
      return { stars: [] };
    }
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

  function readSavedNotes(key, fallbackState) {
    let rawSaved = null;
    try {
      if (typeof window === "undefined" || !window.localStorage) {
        throw new Error("localStorage unavailable");
      }
      rawSaved = window.localStorage.getItem(key);
    } catch (_err) {
      showDegradedBanner();
      const mem = memoryStore.get(key);
      return mem ? sanitizeNotesPayload(mem) : fallbackState;
    }
    if (!rawSaved) {
      return fallbackState;
    }
    try {
      return sanitizeNotesPayload(JSON.parse(rawSaved));
    } catch (_err) {
      return fallbackState;
    }
  }

  function createNotesStore(docId) {
    const key = "clip_atlas::" + String(docId || "unknown") + "::notes";
    const state = readSavedNotes(key, readEmbeddedNotes());
    const starSet = new Set(state.stars);

    function persist() {
      const payload = { stars: Array.from(starSet) };
      memoryStore.set(key, payload);
      try {
        if (typeof window === "undefined" || !window.localStorage) {
          throw new Error("localStorage unavailable");
        }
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
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
