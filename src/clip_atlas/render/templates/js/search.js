"use strict";

((CA) => {
  const CJK_RUN_RE = /[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+/g;
  const LATIN_WORD_RE = /[a-z0-9]+/g;

  function tokenize(text) {
    const tokens = new Set();
    if (!text) {
      return tokens;
    }
    const lower = text.toLowerCase();
    const latinMatches = lower.match(LATIN_WORD_RE);
    if (latinMatches) {
      for (let i = 0; i < latinMatches.length; i += 1) {
        tokens.add(latinMatches[i]);
      }
    }
    const cjkRuns = text.match(CJK_RUN_RE);
    if (cjkRuns) {
      for (let r = 0; r < cjkRuns.length; r += 1) {
        const run = cjkRuns[r];
        for (let i = 0; i < run.length; i += 1) {
          tokens.add(run[i]);
          if (i + 1 < run.length) {
            tokens.add(run.slice(i, i + 2));
          }
        }
      }
    }
    return tokens;
  }

  function buildIndex(cues) {
    const inverted = new Map();
    const textMap = new Map();
    for (let i = 0; i < cues.length; i += 1) {
      const cue = cues[i];
      const combined = (cue.text_primary || "") + " " + (cue.text_secondary || "");
      textMap.set(cue.id, combined.toLowerCase());
      const toks = tokenize(combined);
      toks.forEach((tok) => {
        let bucket = inverted.get(tok);
        if (!bucket) {
          bucket = [];
          inverted.set(tok, bucket);
        }
        bucket.push(cue.id);
      });
    }
    return { inverted, textMap, allIds: cues.map((c) => c.id) };
  }

  function searchIndex(index, rawQuery) {
    const q = (rawQuery || "").trim().toLowerCase();
    if (!q) {
      return index.allIds;
    }
    const terms = q.split(/\s+/).filter(Boolean);
    let candidateSet = null;
    for (let t = 0; t < terms.length; t += 1) {
      const toks = Array.from(tokenize(terms[t]));
      const queryToks = toks.filter((tok) => tok.length >= 2);
      const activeToks = queryToks.length > 0 ? queryToks : toks;
      for (let k = 0; k < activeToks.length; k += 1) {
        const hits = index.inverted.get(activeToks[k]) || [];
        const hitSet = new Set(hits);
        if (candidateSet === null) {
          candidateSet = hitSet;
        } else {
          const next = new Set();
          candidateSet.forEach((id) => {
            if (hitSet.has(id)) {
              next.add(id);
            }
          });
          candidateSet = next;
        }
      }
    }
    const ids = candidateSet ? Array.from(candidateSet) : index.allIds;
    return ids.filter((id) => {
      const full = index.textMap.get(id) || "";
      return terms.every((term) => full.includes(term));
    });
  }

  function debounce(fn, waitMs) {
    let timer = null;
    return (...args) => {
      if (timer !== null) {
        clearTimeout(timer);
      }
      timer = setTimeout(() => {
        timer = null;
        fn(...args);
      }, waitMs);
    };
  }

  CA.search = { tokenize, buildIndex, searchIndex, debounce };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
