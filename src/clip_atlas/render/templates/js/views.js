"use strict";

((CA) => {
  const PAGE_SIZE = 200;

  function appendHighlightedText(container, text, query) {
    const raw = text || "";
    const terms = (query || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (terms.length === 0) {
      container.textContent = raw;
      return;
    }
    const lower = raw.toLowerCase();
    const firstTerm = terms[0];
    let pos = 0;
    while (pos < raw.length) {
      const hit = lower.indexOf(firstTerm, pos);
      if (hit === -1) {
        container.appendChild(document.createTextNode(raw.slice(pos)));
        break;
      }
      if (hit > pos) {
        container.appendChild(document.createTextNode(raw.slice(pos, hit)));
      }
      const mark = document.createElement("mark");
      mark.textContent = raw.slice(hit, hit + firstTerm.length);
      container.appendChild(mark);
      pos = hit + firstTerm.length;
    }
  }

  function renderChapters(doc, onSelectChapter) {
    const list = document.getElementById("chapter-list");
    if (!list) {
      return;
    }
    while (list.firstChild) {
      list.removeChild(list.firstChild);
    }
    const chapters = doc.chapters || [];
    for (let i = 0; i < chapters.length; i += 1) {
      const ch = chapters[i];
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chapter-item";
      const timeSpan = document.createElement("span");
      timeSpan.className = "chapter-time";
      timeSpan.textContent = CA.player.formatTimestamp(ch.start_ms);
      const titleSpan = document.createElement("span");
      titleSpan.textContent = ch.title;
      btn.appendChild(timeSpan);
      btn.appendChild(titleSpan);
      btn.addEventListener("click", () => onSelectChapter(ch));
      list.appendChild(btn);
    }
  }

  function renderKeyframeWall(doc) {
    const wall = document.getElementById("keyframe-wall");
    if (!wall) {
      return;
    }
    while (wall.firstChild) {
      wall.removeChild(wall.firstChild);
    }
    const frames = doc.keyframes || [];
    for (let i = 0; i < frames.length; i += 1) {
      const kf = frames[i];
      const card = document.createElement("button");
      card.type = "button";
      card.className = "kf-card";
      const img = document.createElement("img");
      img.src = kf.webp_base64;
      img.alt = "Keyframe " + String(kf.id);
      const cap = document.createElement("div");
      cap.className = "kf-cap";
      cap.textContent = CA.player.formatTimestamp(kf.timestamp_ms);
      card.appendChild(img);
      card.appendChild(cap);
      card.addEventListener("click", () => CA.player.seekTo(kf.timestamp_ms));
      wall.appendChild(card);
    }
  }

  function bootstrap() {
    const dataNode = document.getElementById("atlas-data");
    if (!dataNode || !dataNode.textContent) {
      return;
    }
    const doc = JSON.parse(dataNode.textContent);
    const metaEl = document.getElementById("doc-meta");
    if (metaEl) {
      const dur = CA.player.formatTimestamp(doc.duration_ms || 0);
      metaEl.textContent =
        dur + " · " + String((doc.chapters || []).length) + " 章节 · " + String((doc.cues || []).length) + " 条字幕";
    }

    CA.player.initPlayer(doc);
    const notesStore = CA.notes.createNotesStore(doc.doc_id);
    const cues = doc.cues || [];
    const cueMap = new Map(cues.map((c) => [c.id, c]));
    const searchIndex = CA.search.buildIndex(cues);

    let currentQuery = "";
    let starsOnly = false;
    let visibleLimit = PAGE_SIZE;

    function renderCues() {
      const list = document.getElementById("cue-list");
      const stats = document.getElementById("search-stats");
      const moreBtn = document.getElementById("load-more-btn");
      if (!list) {
        return;
      }
      let matchedIds = CA.search.searchIndex(searchIndex, currentQuery);
      if (starsOnly) {
        matchedIds = matchedIds.filter((id) => notesStore.isStarred(id));
      }
      if (stats) {
        stats.textContent = "显示 " + String(Math.min(visibleLimit, matchedIds.length)) + " / " + String(matchedIds.length) + " 条字幕";
      }
      const frag = document.createDocumentFragment();
      const slice = matchedIds.slice(0, visibleLimit);
      for (let i = 0; i < slice.length; i += 1) {
        const cue = cueMap.get(slice[i]);
        if (!cue) {
          continue;
        }
        const row = document.createElement("div");
        row.className = "cue-row";
        row.dataset.cueId = String(cue.id);

        const timeBtn = document.createElement("button");
        timeBtn.type = "button";
        timeBtn.className = "cue-time";
        timeBtn.textContent = CA.player.formatTimestamp(cue.start_ms);
        timeBtn.addEventListener("click", () => CA.player.seekTo(cue.start_ms));

        const textWrap = document.createElement("div");
        const primary = document.createElement("div");
        primary.className = "cue-primary";
        appendHighlightedText(primary, cue.text_primary, currentQuery);
        textWrap.appendChild(primary);

        if (cue.text_secondary) {
          const secondary = document.createElement("div");
          secondary.className = "cue-secondary";
          appendHighlightedText(secondary, cue.text_secondary, currentQuery);
          textWrap.appendChild(secondary);
        }

        const starBtn = document.createElement("button");
        starBtn.type = "button";
        starBtn.className = notesStore.isStarred(cue.id) ? "star-btn starred" : "star-btn";
        starBtn.textContent = notesStore.isStarred(cue.id) ? "★" : "☆";
        starBtn.setAttribute("aria-label", "Toggle star");
        starBtn.addEventListener("click", () => {
          const active = notesStore.toggleStar(cue.id);
          starBtn.className = active ? "star-btn starred" : "star-btn";
          starBtn.textContent = active ? "★" : "☆";
          if (starsOnly && !active) {
            renderCues();
          }
        });

        row.appendChild(timeBtn);
        row.appendChild(textWrap);
        row.appendChild(starBtn);
        frag.appendChild(row);
      }
      while (list.firstChild) {
        list.removeChild(list.firstChild);
      }
      list.appendChild(frag);
      if (moreBtn) {
        if (matchedIds.length > visibleLimit) {
          moreBtn.classList.remove("hidden");
        } else {
          moreBtn.classList.add("hidden");
        }
      }
    }

    renderChapters(doc, (ch) => {
      CA.player.seekTo(ch.start_ms);
    });
    renderKeyframeWall(doc);
    renderCues();

    const searchInput = document.getElementById("search-input");
    if (searchInput) {
      const debounced = CA.search.debounce((val) => {
        currentQuery = val;
        visibleLimit = PAGE_SIZE;
        renderCues();
      }, 120);
      searchInput.addEventListener("input", (ev) => {
        debounced(ev.target ? ev.target.value : "");
      });
    }

    const starsBtn = document.getElementById("toggle-stars-btn");
    if (starsBtn) {
      starsBtn.addEventListener("click", () => {
        starsOnly = !starsOnly;
        starsBtn.classList.toggle("active", starsOnly);
        visibleLimit = PAGE_SIZE;
        renderCues();
      });
    }

    const wallBtn = document.getElementById("toggle-wall-btn");
    const wallEl = document.getElementById("keyframe-wall");
    if (wallBtn && wallEl) {
      if (!doc.keyframes || doc.keyframes.length === 0) {
        wallBtn.classList.add("hidden");
      } else {
        wallBtn.addEventListener("click", () => {
          wallEl.classList.toggle("hidden");
          wallBtn.classList.toggle("active", !wallEl.classList.contains("hidden"));
        });
      }
    }

    const moreBtn = document.getElementById("load-more-btn");
    if (moreBtn) {
      moreBtn.addEventListener("click", () => {
        visibleLimit += PAGE_SIZE;
        renderCues();
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap);
  } else {
    bootstrap();
  }
})(window.ClipAtlas = window.ClipAtlas || {});
