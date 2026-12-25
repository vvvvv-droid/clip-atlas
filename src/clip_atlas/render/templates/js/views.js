"use strict";

((CA) => {
  const PAGE_SIZE = 200;
  const LANG_MODES = [["", "双语"], ["primary", "仅主轨"], ["secondary", "仅副轨"]];
  const boundEls = new WeakSet();
  let activeChMap = new Map(), activeChSelect = null, activePreviewCh = null;

  function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; }
  function clearEl(node) { while (node.firstChild) node.removeChild(node.firstChild); }
  function extractHighlightTerms(query) {
    if (CA.search && typeof CA.search.extractHighlightTerms === "function") return CA.search.extractHighlightTerms(query);
    return Array.from(new Set((query || "").trim().toLowerCase().split(/\s+/).filter(Boolean))).sort((a, b) => b.length - a.length);
  }
  function appendHighlightedText(container, text, queryOrTerms) {
    const spans = CA.search && typeof CA.search.findHighlightSpans === "function" ? CA.search.findHighlightSpans(text, queryOrTerms) : [{ text: text || "", mark: false }];
    if (spans.length === 1 && !spans[0].mark) { container.textContent = spans[0].text; return; }
    for (let i = 0; i < spans.length; i += 1) container.appendChild(spans[i].mark ? el("mark", "", spans[i].text) : document.createTextNode(spans[i].text));
  }
  function findActiveCueIndex(cues, timeMs) {
    if (!cues || cues.length === 0 || timeMs < cues[0].start_ms) return -1;
    let lo = 0, hi = cues.length - 1, ans = -1;
    while (lo <= hi) { const mid = (lo + hi) >>> 1; if (cues[mid].start_ms <= timeMs) { ans = mid; lo = mid + 1; } else hi = mid - 1; }
    return ans;
  }
  function findActiveChapterId(chapters, timeMs) {
    for (let i = (chapters ? chapters.length : 0) - 1; i >= 0; i -= 1) if (timeMs >= chapters[i].start_ms && timeMs <= chapters[i].end_ms) return chapters[i].id;
    return null;
  }
  function mountKfCards(host, frames, withChTitle) {
    const frag = document.createDocumentFragment();
    frames.forEach((kf) => {
      const card = el("button", "kf-card"); card.type = "button"; card.dataset.tsMs = String(kf.timestamp_ms);
      const img = el("img"); img.decoding = "async"; img.src = kf.webp_base64; img.alt = "Keyframe " + String(kf.id);
      const cap = el("div", "kf-cap"); cap.appendChild(el("span", "", CA.player.formatTimestamp(kf.timestamp_ms)));
      const ch = withChTitle ? activeChMap.get(String(kf.chapter_id)) : null;
      if (ch) cap.appendChild(el("span", "", ch.title));
      card.appendChild(img); card.appendChild(cap); frag.appendChild(card);
    });
    host.appendChild(frag);
    if (!boundEls.has(host)) {
      boundEls.add(host);
      host.addEventListener("click", (ev) => { const c = ev.target && ev.target.closest ? ev.target.closest(".kf-card") : null; if (c && c.dataset.tsMs) CA.player.seekTo(Number(c.dataset.tsMs)); });
    }
  }
  function renderChapterPreview(doc, chapterId) {
    const box = document.getElementById("chapter-preview");
    if (!box || !doc || !doc.keyframes || doc.keyframes.length === 0 || (chapterId === activePreviewCh && box.childNodes.length > 0)) return;
    const picked = doc.keyframes.filter((k) => k.chapter_id === chapterId), list = picked.length > 0 ? picked : doc.keyframes.slice(0, 3);
    activePreviewCh = chapterId; const ch = activeChMap.get(String(chapterId));
    clearEl(box); box.classList.remove("hidden");
    box.appendChild(el("div", "preview-head", ch ? "本章关键帧 · " + ch.title : "视频关键帧预览"));
    const strip = el("div", "preview-strip"); box.appendChild(strip); mountKfCards(strip, list.slice(0, 4), false);
  }
  function highlightChapter(chapterId, doc) {
    const list = document.getElementById("chapter-list"); if (!list) return;
    const prev = list.querySelector(".chapter-item.active");
    if (!Number.isInteger(chapterId)) { if (prev) prev.classList.remove("active"); return; }
    if (doc) renderChapterPreview(doc, chapterId);
    if (prev && prev.dataset.chapterId === String(chapterId)) return;
    if (prev) prev.classList.remove("active");
    const next = list.querySelector('.chapter-item[data-chapter-id="' + String(chapterId) + '"]');
    if (next) { next.classList.add("active"); if (typeof next.scrollIntoView === "function") next.scrollIntoView({ block: "nearest" }); }
  }
  function updateChapterBadges(doc, notesStore) {
    const list = document.getElementById("chapter-list"); if (!list || !notesStore) return;
    (doc.chapters || []).forEach((ch) => {
      const btn = list.querySelector('.chapter-item[data-chapter-id="' + String(ch.id) + '"]'); if (!btn) return;
      const cnt = (ch.cue_ids || []).filter((id) => notesStore.isStarred(id) || (notesStore.hasNote && notesStore.hasNote(id))).length;
      const old = btn.querySelector(".chapter-badge"); if (old) old.remove();
      if (cnt > 0) { const h = btn.querySelector(".chapter-head"); if (h) h.appendChild(el("span", "chapter-badge", "★ " + String(cnt))); }
    });
  }
  function renderChapters(doc, notesStore, onSelectChapter) {
    const list = document.getElementById("chapter-list"); if (!list) return;
    clearEl(list); activeChMap = new Map(); activeChSelect = onSelectChapter;
    const frag = document.createDocumentFragment();
    (doc.chapters || []).forEach((ch) => {
      activeChMap.set(String(ch.id), ch);
      const btn = el("button", "chapter-item"); btn.type = "button"; btn.dataset.chapterId = String(ch.id);
      const head = el("div", "chapter-head"), dur = Math.max(0, (ch.end_ms || 0) - (ch.start_ms || 0));
      head.appendChild(el("span", "chapter-time", CA.player.formatTimestamp(ch.start_ms) + " · " + CA.player.formatTimestamp(dur)));
      btn.appendChild(head); btn.appendChild(el("span", "", ch.title)); frag.appendChild(btn);
    });
    list.appendChild(frag); updateChapterBadges(doc, notesStore);
    if (!boundEls.has(list)) {
      boundEls.add(list);
      list.addEventListener("click", (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest(".chapter-item") : null;
        const ch = btn ? activeChMap.get(btn.dataset.chapterId || "") : null;
        if (ch && activeChSelect) { highlightChapter(ch.id, doc); activeChSelect(ch); }
      });
    }
  }
  function buildCueRow(cue, terms, notesStore, activeCueId) {
    const row = el("div", cue.id === activeCueId ? "cue-row active" : "cue-row"); row.dataset.cueId = String(cue.id);
    const timeBtn = el("button", "cue-time", CA.player.formatTimestamp(cue.start_ms)); timeBtn.type = "button";
    const textWrap = el("div"), primary = el("div", "cue-primary");
    appendHighlightedText(primary, cue.text_primary, terms); textWrap.appendChild(primary);
    if (cue.text_secondary) { const sec = el("div", "cue-secondary"); appendHighlightedText(sec, cue.text_secondary, terms); textWrap.appendChild(sec); }
    const noteText = notesStore.getNote ? notesStore.getNote(cue.id) : "";
    if (noteText) textWrap.appendChild(el("div", "cue-note-box", noteText));
    const actions = el("div", "cue-actions"), starred = notesStore.isStarred(cue.id);
    const noteBtn = el("button", noteText ? "note-btn has-note" : "note-btn", "✎"); noteBtn.type = "button"; noteBtn.setAttribute("aria-label", "Edit note");
    const starBtn = el("button", starred ? "star-btn starred" : "star-btn", starred ? "★" : "☆"); starBtn.type = "button"; starBtn.setAttribute("aria-label", "Toggle star");
    actions.appendChild(noteBtn); actions.appendChild(starBtn); row.appendChild(timeBtn); row.appendChild(textWrap); row.appendChild(actions);
    return row;
  }
  function syncActiveCue(cues, chapters, view, timeMs, doc) {
    const prog = document.getElementById("reading-progress");
    if (prog && doc && doc.duration_ms > 0) prog.style.width = String(Math.min(100, Math.max(0, (timeMs / doc.duration_ms) * 100))) + "%";
    const chByTime = findActiveChapterId(chapters, timeMs), idx = findActiveCueIndex(cues, timeMs);
    if (idx === -1) {
      if (view.state.activeCueId !== -1) { const s = document.querySelector(".cue-row.active"); if (s) s.classList.remove("active"); view.state.activeCueId = -1; }
      highlightChapter(chByTime, doc); return;
    }
    const cue = cues[idx];
    highlightChapter(chByTime !== null ? chByTime : cue.chapter_id, doc);
    if (!Number.isInteger(cue.id) || cue.id === view.state.activeCueId) return;
    const prevRow = document.querySelector(".cue-row.active"); if (prevRow) prevRow.classList.remove("active");
    view.state.activeCueId = cue.id;
    const pos = view.state.ids.indexOf(cue.id);
    if (pos !== -1 && pos >= view.state.limit && view.state.follow) { view.state.limit = pos + PAGE_SIZE; view.flushDom(false); }
    const nextRow = document.querySelector('.cue-row[data-cue-id="' + String(cue.id) + '"]');
    if (nextRow) { nextRow.classList.add("active"); if (view.state.follow && typeof nextRow.scrollIntoView === "function") nextRow.scrollIntoView({ behavior: "smooth", block: "center" }); }
  }
  function appendChapterDivider(frag, ch, hero) {
    const div = el("div", "ch-divider"); div.appendChild(el("span", "ch-div-title", ch.title)); div.appendChild(el("span", "ch-div-time", CA.player.formatTimestamp(ch.start_ms))); frag.appendChild(div);
    if (hero) { const img = el("img", "book-hero"); img.src = hero.webp_base64; img.alt = ch.title; img.dataset.tsMs = String(hero.timestamp_ms); frag.appendChild(img); }
  }
  function createTranscriptView(cuesOrDoc, notesStore, chaptersArg) {
    const isDoc = Boolean(cuesOrDoc && !Array.isArray(cuesOrDoc)), doc = isDoc ? cuesOrDoc : null;
    const cues = isDoc ? (doc.cues || []) : (cuesOrDoc || []), chapters = isDoc ? (doc.chapters || []) : (chaptersArg || []);
    const cueMap = new Map(cues.map((c) => [c.id, c])), allIds = cues.map((c) => c.id), kfByCh = new Map();
    if (doc && doc.keyframes) doc.keyframes.forEach((k) => { if (!kfByCh.has(k.chapter_id)) kfByCh.set(k.chapter_id, k); });
    let searchIndex = null;
    const state = { query: "", starsOnly: false, follow: true, limit: PAGE_SIZE, rendered: 0, ids: allIds, activeCueId: -1, lastCh: null };
    function flushDom(reset) {
      const list = document.getElementById("cue-list"); if (!list) return;
      if (reset) {
        let matched = allIds;
        if (state.query.trim()) { if (!searchIndex) searchIndex = CA.search.buildIndex(cues); matched = CA.search.searchIndex(searchIndex, state.query); }
        state.ids = state.starsOnly ? matched.filter((id) => notesStore.isStarred(id) || (notesStore.hasNote && notesStore.hasNote(id))) : matched;
        state.rendered = 0; state.lastCh = null; clearEl(list);
      }
      const terms = extractHighlightTerms(state.query), targetEnd = Math.min(state.limit, state.ids.length);
      const showDivs = !state.query.trim() && !state.starsOnly && chapters.length > 1, frag = document.createDocumentFragment();
      for (let i = state.rendered; i < targetEnd; i += 1) {
        const cue = cueMap.get(state.ids[i]); if (!cue) continue;
        if (showDivs && cue.chapter_id !== state.lastCh) { state.lastCh = cue.chapter_id; const ch = activeChMap.get(String(cue.chapter_id)); if (ch) appendChapterDivider(frag, ch, kfByCh.get(ch.id)); }
        frag.appendChild(buildCueRow(cue, terms, notesStore, state.activeCueId));
      }
      list.appendChild(frag); state.rendered = targetEnd;
      const stats = document.getElementById("search-stats"), moreBtn = document.getElementById("load-more-btn");
      if (stats) stats.textContent = "显示 " + String(targetEnd) + " / " + String(state.ids.length) + " 条字幕";
      if (moreBtn) moreBtn.classList.toggle("hidden", state.ids.length <= state.limit);
    }
    const view = { state, cueMap, flushDom }; view.syncPlaybackTime = (timeMs) => syncActiveCue(cues, chapters, view, timeMs, doc);
    return view;
  }
  function openNoteEditor(row, cueId, doc, view, notesStore) {
    const existing = row.querySelector(".cue-note-input"); if (existing) { existing.focus(); return; }
    const wrap = row.children[1]; if (!wrap) return;
    const input = el("input", "cue-note-input"); input.type = "text"; input.placeholder = "输入批注（回车保存，清空删除）..."; input.value = notesStore.getNote(cueId);
    const save = () => {
      const saved = notesStore.setNote(cueId, input.value); input.remove();
      const oldBox = wrap.querySelector(".cue-note-box"); if (oldBox) oldBox.remove();
      if (saved) wrap.appendChild(el("div", "cue-note-box", saved));
      const nb = row.querySelector(".note-btn"); if (nb) nb.classList.toggle("has-note", Boolean(saved));
      updateChapterBadges(doc, notesStore); if (!saved && view.state.starsOnly && !notesStore.isStarred(cueId)) view.flushDom(true);
    };
    input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); input.blur(); } });
    input.addEventListener("blur", save, { once: true }); wrap.appendChild(input); input.focus();
  }
  function bindToolbarExtras(doc, notesStore) {
    const modeBtn = document.getElementById("toggle-mode-btn"), langBtn = document.getElementById("toggle-lang-btn");
    const themeBtn = document.getElementById("toggle-theme-btn"), copyBtn = document.getElementById("copy-md-btn");
    if (modeBtn) modeBtn.addEventListener("click", () => { const b = document.documentElement.dataset.mode !== "book"; document.documentElement.dataset.mode = b ? "book" : ""; modeBtn.classList.toggle("active", b); });
    if (langBtn && doc.is_bilingual) {
      let langIdx = 0; langBtn.classList.remove("hidden");
      langBtn.addEventListener("click", () => { langIdx = (langIdx + 1) % LANG_MODES.length; document.documentElement.dataset.lang = LANG_MODES[langIdx][0]; langBtn.textContent = LANG_MODES[langIdx][1]; langBtn.classList.toggle("active", langIdx > 0); });
    }
    if (themeBtn) themeBtn.addEventListener("click", () => { const lt = document.documentElement.dataset.theme !== "light"; document.documentElement.dataset.theme = lt ? "light" : ""; themeBtn.textContent = lt ? "暗夜" : "纸感"; themeBtn.classList.toggle("active", lt); });
    if (copyBtn) copyBtn.addEventListener("click", () => {
      const md = CA.notes.buildMarkdownSummary(doc, notesStore);
      const fail = () => CA.player.updateStatus("复制失败：当前环境限制剪贴板权限，请使用“导出批注”保存。");
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") navigator.clipboard.writeText(md).then(() => CA.player.updateStatus("已复制 Markdown 笔记到剪贴板。"), fail);
      else fail();
    });
  }
  function jumpToChapter(ch, view) {
    CA.player.seekTo(ch.start_ms); if (!ch.cue_ids || ch.cue_ids.length === 0) return;
    let targetPos = -1, targetId = ch.cue_ids[0];
    for (let i = 0; i < ch.cue_ids.length; i += 1) { const pos = view.state.ids.indexOf(ch.cue_ids[i]); if (pos !== -1) { targetPos = pos; targetId = ch.cue_ids[i]; break; } }
    if (targetPos >= view.state.limit) { view.state.limit = targetPos + PAGE_SIZE; view.flushDom(false); }
    const row = document.querySelector('.cue-row[data-cue-id="' + String(targetId) + '"]');
    if (row && typeof row.scrollIntoView === "function") row.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  function handleCueListClick(ev, doc, view, notesStore) {
    const tgt = ev.target, hero = tgt && tgt.closest ? tgt.closest(".book-hero") : null;
    if (hero && hero.dataset.tsMs) { CA.player.seekTo(Number(hero.dataset.tsMs)); return; }
    if (tgt && tgt.closest && tgt.closest(".cue-note-input")) return;
    const row = tgt && tgt.closest ? tgt.closest(".cue-row") : null; if (!row || !row.dataset.cueId) return;
    const cueId = Number(row.dataset.cueId);
    if (tgt.closest && tgt.closest(".note-btn")) { openNoteEditor(row, cueId, doc, view, notesStore); return; }
    const starBtn = tgt.closest ? tgt.closest(".star-btn") : null;
    if (starBtn) {
      const active = notesStore.toggleStar(cueId); starBtn.className = active ? "star-btn starred" : "star-btn"; starBtn.textContent = active ? "★" : "☆";
      updateChapterBadges(doc, notesStore); if (!active && view.state.starsOnly && !notesStore.hasNote(cueId)) view.flushDom(true); return;
    }
    const sel = typeof window !== "undefined" && window.getSelection ? String(window.getSelection()) : "";
    if (sel.trim() && !(tgt.closest && tgt.closest(".cue-time"))) return;
    const cue = view.cueMap.get(cueId); if (cue) CA.player.seekTo(cue.start_ms);
  }
  function bindControls(doc, view, notesStore) {
    const list = document.getElementById("cue-list"); if (list) list.addEventListener("click", (ev) => handleCueListClick(ev, doc, view, notesStore));
    const searchInput = document.getElementById("search-input");
    if (searchInput) { const deb = CA.search.debounce((val) => { view.state.query = val; view.state.limit = PAGE_SIZE; view.flushDom(true); }, 120); searchInput.addEventListener("input", (ev) => deb(ev.target ? ev.target.value : "")); }
    const followBtn = document.getElementById("toggle-follow-btn"); if (followBtn) followBtn.addEventListener("click", () => { view.state.follow = !view.state.follow; followBtn.classList.toggle("active", view.state.follow); });
    const starsBtn = document.getElementById("toggle-stars-btn"); if (starsBtn) starsBtn.addEventListener("click", () => { view.state.starsOnly = !view.state.starsOnly; starsBtn.classList.toggle("active", view.state.starsOnly); view.state.limit = PAGE_SIZE; view.flushDom(true); });
    const wallBtn = document.getElementById("toggle-wall-btn"), wallEl = document.getElementById("keyframe-wall"); let wallBuilt = false;
    if (wallBtn && wallEl) {
      if (!doc.keyframes || doc.keyframes.length === 0) wallBtn.classList.add("hidden");
      else wallBtn.addEventListener("click", () => {
        if (!wallBuilt) { clearEl(wallEl); mountKfCards(wallEl, doc.keyframes || [], true); wallBuilt = true; }
        const open = wallEl.classList.contains("hidden"); wallEl.classList.toggle("hidden"); wallBtn.classList.toggle("active", open);
        if (open && typeof wallEl.scrollIntoView === "function") wallEl.scrollIntoView({ block: "start" });
      });
    }
    const exportBtn = document.getElementById("export-html-btn"); if (exportBtn) exportBtn.addEventListener("click", () => CA.notes.exportAnnotatedHtml(notesStore, (doc.title || "clip-atlas").replace(/[\\/:*?"<>|]/g, "_") + "-notes.html"));
    const moreBtn = document.getElementById("load-more-btn"); if (moreBtn) moreBtn.addEventListener("click", () => { view.state.limit += PAGE_SIZE; view.flushDom(false); });
    bindToolbarExtras(doc, notesStore);
  }
  function bootstrap() {
    const dataNode = document.getElementById("atlas-data"); if (!dataNode || !dataNode.textContent) return;
    let doc; try { doc = JSON.parse(dataNode.textContent); } catch (_err) { CA.player.updateStatus("数据解析失败：atlas-data JSON 已损坏。"); return; }
    const metaEl = document.getElementById("doc-meta"); if (metaEl) metaEl.textContent = CA.player.formatTimestamp(doc.duration_ms || 0) + " · " + String((doc.chapters || []).length) + " 章节 · " + String((doc.cues || []).length) + " 条字幕";
    const notesStore = CA.notes.createNotesStore(doc.doc_id), view = createTranscriptView(doc, notesStore);
    CA.player.initPlayer(doc, view.syncPlaybackTime); renderChapters(doc, notesStore, (ch) => jumpToChapter(ch, view));
    if (doc.chapters && doc.chapters.length > 0) renderChapterPreview(doc, doc.chapters[0].id);
    view.flushDom(true); bindControls(doc, view, notesStore);
  }
  CA.views = { appendHighlightedText, extractHighlightTerms, findActiveCueIndex, findActiveChapterId, createTranscriptView };
  if (typeof document !== "undefined") { if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bootstrap); else bootstrap(); }
})(typeof window !== "undefined" ? (window.ClipAtlas = window.ClipAtlas || {}) : (globalThis.ClipAtlas = globalThis.ClipAtlas || {}));
