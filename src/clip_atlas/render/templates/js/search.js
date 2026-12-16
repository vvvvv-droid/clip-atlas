"use strict";

((CA) => {
  const CJK_RUN_RE = /[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+/g;
  const LATIN_WORD_RE = /[a-z0-9]+/g;
  const SINGLE_LATIN_RE = /^[a-z0-9]$/;
  const SCRIPT_SEGMENT_RE =
    /[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+|[^\s\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+/gi;

  function splitQueryTerms(rawQuery) {
    const q = (rawQuery || "").trim().toLowerCase();
    if (!q) return [];
    const out = [];
    const chunks = q.split(/\s+/).filter(Boolean);
    for (let i = 0; i < chunks.length; i += 1) {
      const segs = chunks[i].match(SCRIPT_SEGMENT_RE);
      if (segs && segs.length > 1) {
        for (let s = 0; s < segs.length; s += 1) out.push(segs[s]);
      } else {
        out.push(chunks[i]);
      }
    }
    return out;
  }

  function tokenize(text) {
    const tokens = new Set();
    if (!text) return tokens;
    const lower = text.toLowerCase();
    const latinMatches = lower.match(LATIN_WORD_RE);
    if (latinMatches) {
      for (let i = 0; i < latinMatches.length; i += 1) {
        const word = latinMatches[i];
        if (word.length === 1) tokens.add(word);
        else {
          for (let j = 0; j + 1 < word.length; j += 1) tokens.add(word.slice(j, j + 2));
        }
      }
    }
    const cjkRuns = text.match(CJK_RUN_RE);
    if (cjkRuns) {
      for (let r = 0; r < cjkRuns.length; r += 1) {
        const run = cjkRuns[r];
        for (let i = 0; i < run.length; i += 1) {
          tokens.add(run[i]);
          if (i + 1 < run.length) tokens.add(run.slice(i, i + 2));
        }
      }
    }
    return tokens;
  }

  function ensureSortedCues(cues) {
    for (let i = 1; i < cues.length; i += 1) {
      if (cues[i].id < cues[i - 1].id) return cues.slice().sort((a, b) => a.id - b.id);
    }
    return cues;
  }

  function buildIndex(cues) {
    const ordered = ensureSortedCues(cues);
    const inverted = new Map();
    const textMap = new Map();
    const allIds = new Array(ordered.length);
    for (let i = 0; i < ordered.length; i += 1) {
      const cue = ordered[i];
      allIds[i] = cue.id;
      const combined = (cue.text_primary || "") + "\n" + (cue.text_secondary || "");
      textMap.set(cue.id, combined.toLowerCase());
      tokenize(combined).forEach((tok) => {
        let bucket = inverted.get(tok);
        if (!bucket) {
          bucket = [];
          inverted.set(tok, bucket);
        }
        bucket.push(cue.id);
      });
    }
    return { inverted, textMap, allIds };
  }

  function lowerBound(arr, target, startLo) {
    let lo = startLo;
    let hi = arr.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (arr[mid] < target) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  function intersectSorted(small, large) {
    const out = [];
    if (large.length > small.length * 4) {
      let lo = 0;
      for (let i = 0; i < small.length && lo < large.length; i += 1) {
        const target = small[i];
        lo = lowerBound(large, target, lo);
        if (lo < large.length && large[lo] === target) {
          out.push(target);
          lo += 1;
        }
      }
      return out;
    }
    let i = 0;
    let j = 0;
    while (i < small.length && j < large.length) {
      const va = small[i];
      const vb = large[j];
      if (va === vb) {
        out.push(va);
        i += 1;
        j += 1;
      } else if (va < vb) i += 1;
      else j += 1;
    }
    return out;
  }

  function collectPostings(index, terms) {
    const lists = [];
    let sawToken = false;
    for (let t = 0; t < terms.length; t += 1) {
      const toks = Array.from(tokenize(terms[t]));
      if (toks.length === 0) continue;
      const bigrams = toks.filter((tok) => tok.length >= 2);
      const activeToks =
        bigrams.length > 0 ? bigrams : toks.filter((tok) => !SINGLE_LATIN_RE.test(tok));
      if (activeToks.length === 0) continue;
      sawToken = true;
      for (let k = 0; k < activeToks.length; k += 1) {
        const hits = index.inverted.get(activeToks[k]);
        if (!hits || hits.length === 0) return { sawToken: true, lists: [] };
        lists.push(hits);
      }
    }
    lists.sort((x, y) => x.length - y.length);
    return { sawToken, lists };
  }

  function searchIndex(index, rawQuery) {
    const terms = splitQueryTerms(rawQuery);
    if (terms.length === 0) return index.allIds;
    const { sawToken, lists } = collectPostings(index, terms);
    let candidates = index.allIds;
    if (sawToken) {
      if (lists.length === 0) return [];
      candidates = lists[0];
      for (let i = 1; i < lists.length && candidates.length > 0; i += 1) {
        candidates = intersectSorted(candidates, lists[i]);
      }
    }
    return candidates.filter((id) => {
      const full = index.textMap.get(id) || "";
      return terms.every((term) => full.includes(term));
    });
  }

  function debounce(fn, waitMs) {
    let timer = null;
    return (...args) => {
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        fn(...args);
      }, waitMs);
    };
  }

  CA.search = { splitQueryTerms, tokenize, buildIndex, searchIndex, debounce };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
