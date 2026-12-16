"use strict";

((CA) => {
  const PAGE_SIZE = 200;
  let chaptersBound = false, wallBound = false;
  let activeChMap = new Map(), activeChSelect = null;

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function clearEl(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  function extractHighlightTerms(query) {
    if (CA.search && typeof CA.search.extractHighlightTerms === "function") return CA.search.extractHighlightTerms(query);
    return Array.from(new Set((query || "").trim().toLowerCase().split(/\s+/).filter(Boolean))).sort((a, b) => b.length - a.length);
  }

  function appendHighlightedText(container, text, queryOrTerms) {
    const spans = CA.search && typeof CA.search.findHighlightSpans === "function"
      ? CA.search.findHighlightSpans(text, queryOrTerms) : [{ text: text || "", mark: false }];
    if (spans.length === 1 && !spans[0].mark) { container.textContent = spans[0].text; return; }
    for (let i = 0; i < spans.length; i += 1) {
      container.appendChild(spans[i].mark ? el("mark", "", spans[i].text) : document.createTextNode(spans[i].text));
    }
  }

  function findActiveCueIndex(cues, timeMs) {
    if (!cues || cues.length === 0 || timeMs < cues[0].start_ms) return -1;
    let lo = 0, hi = cues.length - 1, ans = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >>> 1;
      if (cues[mid].start_ms <= timeMs) { ans = mid; lo = mid + 1; } else hi = mid - 1;
    }
    return ans;
  }

  function findActiveChapterId(chapters, timeMs) {
    for (let i = (chapters ? chapters.length : 0) - 1; i >= 0; i -= 1) {
      if (timeMs >= chapters[i].start_ms && timeMs <= chapters[i].end_ms) return chapters[i].id;
    }
    return null;
  }

  function highlightChapter(chapterId) {
    const list = document.getElementById("chapter-list");
    if (!list) return;
    const prev = list.querySelector(".chapter-item.active");
    if (!Number.isInteger(chapterId)) { if (prev) prev.classList.remove("active"); return; }
    if (prev && prev.dataset.chapterId === String(chapterId)) return;
    if (prev) prev.classList.remove("active");
    const next = list.querySelector('.chapter-item[data-chapter-id="' + String(chapterId) + '"]');
    if (next) next.classList.add("active");
  }

  function renderChapters(doc, onSelectChapter) {
    const list = document.getElementById("chapter-list");
    if (!list) return;
    clearEl(list); activeChMap = new Map(); activeChSelect = onSelectChapter;
    const frag = document.createDocumentFragment();
    (doc.chapters || []).forEach((ch) => {
      activeChMap.set(String(ch.id), ch);
      const btn = el("button", "chapter-item"); btn.type = "button"; btn.dataset.chapterId = String(ch.id);
      btn.appendChild(el("span", "chapter-time", CA.player.formatTimestamp(ch.start_ms))); btn.appendChild(el("span", "", ch.title));
      frag.appendChild(btn);
    });
    list.appendChild(frag);
    if (!chaptersBound) {
      chaptersBound = true;
      list.addEventListener("click", (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest(".chapter-item") : null;
        const ch = btn ? activeChMap.get(btn.dataset.chapterId || "") : null;
        if (ch && activeChSelect) { highlightChapter(ch.id); activeChSelect(ch); }
      });
    }
  }
  function renderKeyframeWall(doc) {
    const wall = document.getElementById("keyframe-wall");
    if (!wall) return;
    clearEl(wall);
    const frag = document.createDocumentFragment();
    (doc.keyframes || []).forEach((kf) => {
      const card = el("button", "kf-card"); card.type = "button"; card.dataset.tsMs = String(kf.timestamp_ms);
      const img = el("img"); img.loading = "lazy"; img.decoding = "async"; img.src = kf.webp_base64; img.alt = "Keyframe " + String(kf.id);
      card.appendChild(img); card.appendChild(el("div", "kf-cap", CA.player.formatTimestamp(kf.timestamp_ms)));
      frag.appendChild(card);
    });
    wall.appendChild(frag);
    if (!wallBound) {
      wallBound = true;
      wall.addEventListener("click", (ev) => {
        const card = ev.target && ev.target.closest ? ev.target.closest(".kf-card") : null;
        if (card && card.dataset.tsMs) CA.player.seekTo(Number(card.dataset.tsMs));
      });
    }
  }

  function buildCueRow(cue, terms, notesStore, activeCueId) {
    const row = el("div", cue.id === activeCueId ? "cue-row active" : "cue-row");
    row.dataset.cueId = String(cue.id);
    const timeBtn = el("button", "cue-time", CA.player.formatTimestamp(cue.start_ms));
    timeBtn.type = "button";
    const textWrap = el("div"), primary = el("div", "cue-primary");
    appendHighlightedText(primary, cue.text_primary, terms);
    textWrap.appendChild(primary);
    if (cue.text_secondary) {
      const sec = el("div", "cue-secondary");
      appendHighlightedText(sec, cue.text_secondary, terms);
      textWrap.appendChild(sec);
    }
    const starred = notesStore.isStarred(cue.id);
    const starBtn = el("button", starred ? "star-btn starred" : "star-btn", starred ? "★" : "☆");
    starBtn.type = "button"; starBtn.setAttribute("aria-label", "Toggle star");
    row.appendChild(timeBtn); row.appendChild(textWrap); row.appendChild(starBtn);
    return row;
  }

  function syncActiveCue(cues, chapters, view, timeMs) {
    const idx = findActiveCueIndex(cues, timeMs);
    if (idx === -1) {
      if (view.state.activeCueId !== -1) { const s = document.querySelector(".cue-row.active"); if (s) s.classList.remove("active"); view.state.activeCueId = -1; }
      highlightChapter(findActiveChapterId(chapters, timeMs));
      return;
    }
    const cue = cues[idx];
    if (!Number.isInteger(cue.id) || cue.id === view.state.activeCueId) return;
    const prevRow = document.querySelector(".cue-row.active"); if (prevRow) prevRow.classList.remove("active");
    view.state.activeCueId = cue.id; highlightChapter(cue.chapter_id);
    const pos = view.state.ids.indexOf(cue.id);
    if (pos !== -1 && pos >= view.state.limit && view.state.follow) { view.state.limit = pos + PAGE_SIZE; view.flushDom(false); }
    const nextRow = document.querySelector('.cue-row[data-cue-id="' + String(cue.id) + '"]');
    if (nextRow) {
      nextRow.classList.add("active");
      if (view.state.follow && typeof nextRow.scrollIntoView === "function") nextRow.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  function createTranscriptView(cues, notesStore, chapters) {
    const cueMap = new Map(cues.map((c) => [c.id, c]));
    const allIds = cues.map((c) => c.id);
    let searchIndex = null;
    const state = { query: "", starsOnly: false, follow: true, limit: PAGE_SIZE, rendered: 0, ids: allIds, activeCueId: -1 };
    function flushDom(reset) {
      const list = document.getElementById("cue-list");
      if (!list) return;
      if (reset) {
        let matched = allIds;
        if (state.query.trim()) {
          if (!searchIndex) searchIndex = CA.search.buildIndex(cues);
          matched = CA.search.searchIndex(searchIndex, state.query);
        }
        state.ids = state.starsOnly ? matched.filter((id) => notesStore.isStarred(id)) : matched;
        state.rendered = 0; clearEl(list);
      }
      const terms = extractHighlightTerms(state.query), targetEnd = Math.min(state.limit, state.ids.length);
      const frag = document.createDocumentFragment();
      for (let i = state.rendered; i < targetEnd; i += 1) {
        const cue = cueMap.get(state.ids[i]);
        if (cue) frag.appendChild(buildCueRow(cue, terms, notesStore, state.activeCueId));
      }
      list.appendChild(frag); state.rendered = targetEnd;
      const stats = document.getElementById("search-stats"), moreBtn = document.getElementById("load-more-btn");
      if (stats) stats.textContent = "显示 " + String(targetEnd) + " / " + String(state.ids.length) + " 条字幕";
      if (moreBtn) moreBtn.classList.toggle("hidden", state.ids.length <= state.limit);
    }
    const view = { state, cueMap, flushDom };
    view.syncPlaybackTime = (timeMs) => syncActiveCue(cues, chapters || [], view, timeMs);
    return view;
  }

  function jumpToChapter(ch, view) {
    CA.player.seekTo(ch.start_ms);
    if (!ch.cue_ids || ch.cue_ids.length === 0) return;
    let targetPos = -1, targetId = ch.cue_ids[0];
    for (let i = 0; i < ch.cue_ids.length; i += 1) {
      const pos = view.state.ids.indexOf(ch.cue_ids[i]);
      if (pos !== -1) { targetPos = pos; targetId = ch.cue_ids[i]; break; }
    }
    if (targetPos >= view.state.limit) { view.state.limit = targetPos + PAGE_SIZE; view.flushDom(false); }
    if (!Number.isInteger(targetId)) return;
    const row = document.querySelector('.cue-row[data-cue-id="' + String(targetId) + '"]');
    if (row && typeof row.scrollIntoView === "function") row.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  function bindControls(doc, view, notesStore) {
    const list = document.getElementById("cue-list");
    if (list) list.addEventListener("click", (ev) => {
      const tgt = ev.target, row = tgt && tgt.closest ? tgt.closest(".cue-row") : null;
      if (!row || !row.dataset.cueId) return;
      const cueId = Number(row.dataset.cueId), starBtn = tgt.closest ? tgt.closest(".star-btn") : null;
      if (starBtn) {
        const active = notesStore.toggleStar(cueId);
        starBtn.className = active ? "star-btn starred" : "star-btn"; starBtn.textContent = active ? "★" : "☆";
        if (!active && view.state.starsOnly) view.flushDom(true);
        return;
      }
      const sel = typeof window !== "undefined" && window.getSelection ? String(window.getSelection()) : "";
      if (sel.trim() && !(tgt.closest && tgt.closest(".cue-time"))) return;
      const cue = view.cueMap.get(cueId);
      if (cue) CA.player.seekTo(cue.start_ms);
    });
    const searchInput = document.getElementById("search-input");
    if (searchInput) {
      const debounced = CA.search.debounce((val) => { view.state.query = val; view.state.limit = PAGE_SIZE; view.flushDom(true); }, 120);
      searchInput.addEventListener("input", (ev) => debounced(ev.target ? ev.target.value : ""));
    }
    const followBtn = document.getElementById("toggle-follow-btn");
    if (followBtn) followBtn.addEventListener("click", () => { view.state.follow = !view.state.follow; followBtn.classList.toggle("active", view.state.follow); });
    const starsBtn = document.getElementById("toggle-stars-btn");
    if (starsBtn) starsBtn.addEventListener("click", () => { view.state.starsOnly = !view.state.starsOnly; starsBtn.classList.toggle("active", view.state.starsOnly); view.state.limit = PAGE_SIZE; view.flushDom(true); });
    const wallBtn = document.getElementById("toggle-wall-btn"), wallEl = document.getElementById("keyframe-wall");
    let wallBuilt = false;
    if (wallBtn && wallEl) {
      if (!doc.keyframes || doc.keyframes.length === 0) wallBtn.classList.add("hidden");
      else wallBtn.addEventListener("click", () => { if (!wallBuilt) { renderKeyframeWall(doc); wallBuilt = true; } wallEl.classList.toggle("hidden"); wallBtn.classList.toggle("active", !wallEl.classList.contains("hidden")); });
    }
    const exportBtn = document.getElementById("export-html-btn");
    if (exportBtn) exportBtn.addEventListener("click", () => CA.notes.exportAnnotatedHtml(notesStore, (doc.title || "clip-atlas").replace(/[\\/:*?"<>|]/g, "_") + "-notes.html"));
    const moreBtn = document.getElementById("load-more-btn");
    if (moreBtn) moreBtn.addEventListener("click", () => { view.state.limit += PAGE_SIZE; view.flushDom(false); });
  }
  function bootstrap() {
    const dataNode = document.getElementById("atlas-data");
    if (!dataNode || !dataNode.textContent) return;
    let doc;
    try { doc = JSON.parse(dataNode.textContent); } catch (_err) {
      const st = document.getElementById("player-status");
      if (st) st.textContent = "数据解析失败：atlas-data JSON 已损坏。";
      return;
    }
    const metaEl = document.getElementById("doc-meta");
    if (metaEl) metaEl.textContent = CA.player.formatTimestamp(doc.duration_ms || 0) + " · " + String((doc.chapters || []).length) + " 章节 · " + String((doc.cues || []).length) + " 条字幕";
    const notesStore = CA.notes.createNotesStore(doc.doc_id);
    const view = createTranscriptView(doc.cues || [], notesStore, doc.chapters || []);
    CA.player.initPlayer(doc, view.syncPlaybackTime);
    renderChapters(doc, (ch) => jumpToChapter(ch, view));
    view.flushDom(true); bindControls(doc, view, notesStore);
  }

  CA.views = { appendHighlightedText, extractHighlightTerms, findActiveCueIndex, createTranscriptView };
  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bootstrap); else bootstrap();
  }
})(typeof window !== "undefined" ? (window.ClipAtlas = window.ClipAtlas || {}) : (globalThis.ClipAtlas = globalThis.ClipAtlas || {}));
