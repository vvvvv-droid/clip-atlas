"use strict";

((CA) => {
  const SINGLE_LATIN_RE = /^[a-z0-9]$/;
  const SCRIPT_SEGMENT_RE =
    /[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+|[^\s\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+/gi;

  function isCjkCode(code) {
    return (
      (code >= 0x4e00 && code <= 0x9fff) ||
      (code >= 0x3040 && code <= 0x30ff) ||
      (code >= 0xac00 && code <= 0xd7af)
    );
  }

  function isLatinCode(code) {
    return (code >= 0x61 && code <= 0x7a) || (code >= 0x30 && code <= 0x39);
  }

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

  function extractHighlightTerms(query) {
    return Array.from(new Set(splitQueryTerms(query))).sort((a, b) => b.length - a.length);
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

  function findHighlightSpans(text, queryOrTerms) {
    const raw = text || "";
    const terms = Array.isArray(queryOrTerms) ? queryOrTerms : extractHighlightTerms(queryOrTerms);
    if (terms.length === 0) return [{ text: raw, mark: false }];
    const lower = raw.toLowerCase();
    const offsetMap = lower.length === raw.length ? null : buildLowerOffsetMap(raw);
    const toRaw = (idx) => (offsetMap ? offsetMap[Math.min(idx, offsetMap.length - 1)] : idx);
    const spans = [];
    let pos = 0;
    while (pos < lower.length) {
      let bestHit = -1;
      let bestLen = 0;
      for (let t = 0; t < terms.length; t += 1) {
        const hit = lower.indexOf(terms[t], pos);
        const wins = bestHit === -1 || hit < bestHit || (hit === bestHit && terms[t].length > bestLen);
        if (hit !== -1 && wins) { bestHit = hit; bestLen = terms[t].length; }
      }
      if (bestHit === -1) { spans.push({ text: raw.slice(toRaw(pos)), mark: false }); break; }
      const rawPos = toRaw(pos);
      const rawStart = toRaw(bestHit);
      let nextPos = bestHit + bestLen;
      let rawEnd = toRaw(nextPos);
      if (rawEnd <= rawStart && rawStart < raw.length) {
        rawEnd = rawStart + 1;
        while (nextPos < lower.length && toRaw(nextPos) < rawEnd) nextPos += 1;
      }
      if (rawStart > rawPos) spans.push({ text: raw.slice(rawPos, rawStart), mark: false });
      spans.push({ text: raw.slice(rawStart, rawEnd), mark: true });
      pos = nextPos;
    }
    return spans;
  }

  function scanTokens(lower, emit) {
    const len = lower.length;
    let i = 0;
    while (i < len) {
      const code = lower.charCodeAt(i);
      if (isLatinCode(code)) {
        const start = i;
        while (i < len && isLatinCode(lower.charCodeAt(i))) i += 1;
        if (i - start === 1) emit(lower[start]);
        else for (let j = start; j + 1 < i; j += 1) emit(lower.slice(j, j + 2));
      } else if (isCjkCode(code)) {
        const start = i;
        while (i < len && isCjkCode(lower.charCodeAt(i))) i += 1;
        for (let j = start; j < i; j += 1) {
          emit(lower[j]);
          if (j + 1 < i) emit(lower.slice(j, j + 2));
        }
      } else i += 1;
    }
  }

  function tokenize(text) {
    const tokens = new Set();
    if (!text) return tokens;
    scanTokens(text.toLowerCase(), (tok) => tokens.add(tok));
    return tokens;
  }

  function ensureSortedCues(cues) {
    for (let i = 1; i < cues.length; i += 1) {
      if (cues[i].id < cues[i - 1].id) return cues.slice().sort((a, b) => a.id - b.id);
    }
    return cues;
  }

  function pushPosting(inverted, tok, id) {
    const bucket = inverted.get(tok);
    if (!bucket) { inverted.set(tok, [id]); return; }
    if (bucket[bucket.length - 1] !== id) bucket.push(id);
  }

  function buildIndex(cues) {
    const ordered = ensureSortedCues(cues);
    const inverted = new Map();
    const textMap = new Map();
    const allIds = new Array(ordered.length);
    for (let i = 0; i < ordered.length; i += 1) {
      const cue = ordered[i];
      const id = cue.id;
      allIds[i] = id;
      const lower = ((cue.text_primary || "") + "\n" + (cue.text_secondary || "")).toLowerCase();
      textMap.set(id, lower);
      scanTokens(lower, (tok) => pushPosting(inverted, tok, id));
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
        if (lo < large.length && large[lo] === target) { out.push(target); lo += 1; }
      }
      return out;
    }
    let i = 0;
    let j = 0;
    while (i < small.length && j < large.length) {
      const va = small[i];
      const vb = large[j];
      if (va === vb) { out.push(va); i += 1; j += 1; }
      else if (va < vb) i += 1;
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
      timer = setTimeout(() => { timer = null; fn(...args); }, waitMs);
    };
  }

  CA.search = {
    splitQueryTerms, extractHighlightTerms, findHighlightSpans,
    tokenize, buildIndex, searchIndex, debounce,
  };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
