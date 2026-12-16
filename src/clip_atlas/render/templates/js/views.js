"use strict";

((CA) => {
  const PAGE_SIZE = 200;

  function extractHighlightTerms(query) {
    const rawTerms =
      CA.search && typeof CA.search.splitQueryTerms === "function"
        ? CA.search.splitQueryTerms(query)
        : (query || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
    return Array.from(new Set(rawTerms)).sort((a, b) => b.length - a.length);
  }

  function buildLowerOffsetMap(raw) {
    const map = [];
    for (let i = 0; i < raw.length; i += 1) {
      const folded = raw[i].toLowerCase();
      for (let k = 0; k < folded.length; k += 1) map.push(i);
    }
    map.push(raw.length);
    return map;
  }

  function appendHighlightedText(container, text, query) {
    const raw = text || "";
    const terms = extractHighlightTerms(query);
    if (terms.length === 0) { container.textContent = raw; return; }
    const lower = raw.toLowerCase();
    const offsetMap = lower.length === raw.length ? null : buildLowerOffsetMap(raw);
    const toRaw = (idx) => (offsetMap ? offsetMap[Math.min(idx, offsetMap.length - 1)] : idx);
    let pos = 0;
    while (pos < lower.length) {
      let bestHit = -1;
      let bestLen = 0;
      for (let t = 0; t < terms.length; t += 1) {
        const hit = lower.indexOf(terms[t], pos);
        const wins = bestHit === -1 || hit < bestHit || (hit === bestHit && terms[t].length > bestLen);
        if (hit !== -1 && wins) { bestHit = hit; bestLen = terms[t].length; }
      }
      if (bestHit === -1) {
        container.appendChild(document.createTextNode(raw.slice(toRaw(pos))));
        break;
      }
      const rawPos = toRaw(pos);
      const rawStart = toRaw(bestHit);
      const rawEnd = toRaw(bestHit + bestLen);
      if (rawStart > rawPos) container.appendChild(document.createTextNode(raw.slice(rawPos, rawStart)));
      container.appendChild(el("mark", "", raw.slice(rawStart, rawEnd)));
      pos = bestHit + bestLen;
    }
  }

  function clearEl(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function renderChapters(doc, onSelectChapter) {
    const list = document.getElementById("chapter-list");
    if (!list) return;
    clearEl(list);
    (doc.chapters || []).forEach((ch) => {
      const btn = el("button", "chapter-item");
      btn.type = "button";
      btn.dataset.chapterId = String(ch.id);
      btn.appendChild(el("span", "chapter-time", CA.player.formatTimestamp(ch.start_ms)));
      btn.appendChild(el("span", "", ch.title));
      btn.addEventListener("click", () => {
        const prev = list.querySelector(".chapter-item.active");
        if (prev) prev.classList.remove("active");
        btn.classList.add("active");
        onSelectChapter(ch);
      });
      list.appendChild(btn);
    });
  }

  function renderKeyframeWall(doc) {
    const wall = document.getElementById("keyframe-wall");
    if (!wall) return;
    clearEl(wall);
    (doc.keyframes || []).forEach((kf) => {
      const card = el("button", "kf-card");
      card.type = "button";
      const img = el("img");
      img.src = kf.webp_base64;
      img.alt = "Keyframe " + String(kf.id);
      card.appendChild(img);
      card.appendChild(el("div", "kf-cap", CA.player.formatTimestamp(kf.timestamp_ms)));
      card.addEventListener("click", () => CA.player.seekTo(kf.timestamp_ms));
      wall.appendChild(card);
    });
  }

  function buildCueRow(cue, currentQuery, notesStore, onUnstar) {
    const row = el("div", "cue-row");
    row.dataset.cueId = String(cue.id);
    const timeBtn = el("button", "cue-time", CA.player.formatTimestamp(cue.start_ms));
    timeBtn.type = "button";
    timeBtn.addEventListener("click", () => CA.player.seekTo(cue.start_ms));
    const textWrap = el("div");
    const primary = el("div", "cue-primary");
    appendHighlightedText(primary, cue.text_primary, currentQuery);
    textWrap.appendChild(primary);
    if (cue.text_secondary) {
      const secondary = el("div", "cue-secondary");
      appendHighlightedText(secondary, cue.text_secondary, currentQuery);
      textWrap.appendChild(secondary);
    }
    const starred = notesStore.isStarred(cue.id);
    const starBtn = el("button", starred ? "star-btn starred" : "star-btn", starred ? "★" : "☆");
    starBtn.type = "button";
    starBtn.setAttribute("aria-label", "Toggle star");
    starBtn.addEventListener("click", () => {
      const active = notesStore.toggleStar(cue.id);
      starBtn.className = active ? "star-btn starred" : "star-btn";
      starBtn.textContent = active ? "★" : "☆";
      if (!active) onUnstar();
    });
    row.appendChild(timeBtn);
    row.appendChild(textWrap);
    row.appendChild(starBtn);
    return row;
  }

  function createTranscriptView(cues, notesStore) {
    const cueMap = new Map(cues.map((c) => [c.id, c]));
    const searchIndex = CA.search.buildIndex(cues);
    const state = { query: "", starsOnly: false, limit: PAGE_SIZE, rendered: 0, ids: [] };

    function flushDom(reset) {
      const list = document.getElementById("cue-list");
      const stats = document.getElementById("search-stats");
      const moreBtn = document.getElementById("load-more-btn");
      if (!list) return;
      if (reset) {
        const matched = CA.search.searchIndex(searchIndex, state.query);
        state.ids = state.starsOnly ? matched.filter((id) => notesStore.isStarred(id)) : matched;
        state.rendered = 0;
        clearEl(list);
      }
      const targetEnd = Math.min(state.limit, state.ids.length);
      const frag = document.createDocumentFragment();
      for (let i = state.rendered; i < targetEnd; i += 1) {
        const cue = cueMap.get(state.ids[i]);
        if (cue) {
          frag.appendChild(buildCueRow(cue, state.query, notesStore, () => {
            if (state.starsOnly) flushDom(true);
          }));
        }
      }
      list.appendChild(frag);
      state.rendered = targetEnd;
      if (stats) stats.textContent = "显示 " + String(targetEnd) + " / " + String(state.ids.length) + " 条字幕";
      if (moreBtn) moreBtn.classList.toggle("hidden", state.ids.length <= state.limit);
    }

    return { state, flushDom };
  }

  function jumpToChapter(ch, view) {
    CA.player.seekTo(ch.start_ms);
    if (!ch.cue_ids || ch.cue_ids.length === 0) return;
    let targetPos = -1;
    let targetId = ch.cue_ids[0];
    for (let i = 0; i < ch.cue_ids.length; i += 1) {
      const pos = view.state.ids.indexOf(ch.cue_ids[i]);
      if (pos !== -1) { targetPos = pos; targetId = ch.cue_ids[i]; break; }
    }
    if (targetPos >= view.state.limit) {
      view.state.limit = targetPos + PAGE_SIZE;
      view.flushDom(false);
    }
    const row = document.querySelector('.cue-row[data-cue-id="' + String(targetId) + '"]');
    if (row && typeof row.scrollIntoView === "function") {
      row.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  function bindToolbarControls(doc, view) {
    const searchInput = document.getElementById("search-input");
    if (searchInput) {
      const debounced = CA.search.debounce((val) => {
        view.state.query = val; view.state.limit = PAGE_SIZE; view.flushDom(true);
      }, 120);
      searchInput.addEventListener("input", (ev) => debounced(ev.target ? ev.target.value : ""));
    }
    const starsBtn = document.getElementById("toggle-stars-btn");
    if (starsBtn) {
      starsBtn.addEventListener("click", () => {
        view.state.starsOnly = !view.state.starsOnly;
        starsBtn.classList.toggle("active", view.state.starsOnly);
        view.state.limit = PAGE_SIZE;
        view.flushDom(true);
      });
    }
    const wallBtn = document.getElementById("toggle-wall-btn");
    const wallEl = document.getElementById("keyframe-wall");
    if (wallBtn && wallEl) {
      if (!doc.keyframes || doc.keyframes.length === 0) wallBtn.classList.add("hidden");
      else {
        wallBtn.addEventListener("click", () => {
          wallEl.classList.toggle("hidden");
          wallBtn.classList.toggle("active", !wallEl.classList.contains("hidden"));
        });
      }
    }
    const moreBtn = document.getElementById("load-more-btn");
    if (moreBtn) {
      moreBtn.addEventListener("click", () => { view.state.limit += PAGE_SIZE; view.flushDom(false); });
    }
  }

  function bootstrap() {
    const dataNode = document.getElementById("atlas-data");
    if (!dataNode || !dataNode.textContent) return;
    const doc = JSON.parse(dataNode.textContent);
    const metaEl = document.getElementById("doc-meta");
    if (metaEl) {
      const chCount = String((doc.chapters || []).length);
      const cueCount = String((doc.cues || []).length);
      metaEl.textContent =
        CA.player.formatTimestamp(doc.duration_ms || 0) + " · " + chCount + " 章节 · " + cueCount + " 条字幕";
    }
    CA.player.initPlayer(doc);
    const notesStore = CA.notes.createNotesStore(doc.doc_id);
    const view = createTranscriptView(doc.cues || [], notesStore);
    renderChapters(doc, (ch) => jumpToChapter(ch, view));
    renderKeyframeWall(doc);
    view.flushDom(true);
    bindToolbarControls(doc, view);
  }

  CA.views = { appendHighlightedText, extractHighlightTerms, createTranscriptView };
  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bootstrap);
    else bootstrap();
  }
})(typeof window !== "undefined" ? (window.ClipAtlas = window.ClipAtlas || {}) : (globalThis.ClipAtlas = globalThis.ClipAtlas || {}));
