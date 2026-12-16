"use strict";

((CA) => {
  const FULL_HASH_LIMIT = 524288;
  const EDGE_CHUNK_BYTES = 262144;
  const FNV_OFFSET = 0xcbf29ce484222325n;
  const FNV_PRIME = 0x100000001b3n;
  const BYTE_BIGINTS = Array.from({ length: 256 }, (_v, idx) => BigInt(idx));

  function fnv1aUpdate(hash, bytes) {
    let h = hash;
    for (let i = 0; i < bytes.length; i += 1) {
      h = BigInt.asUintN(64, (h ^ BYTE_BIGINTS[bytes[i]]) * FNV_PRIME);
    }
    return h;
  }

  function encodeAscii(str) {
    const out = new Uint8Array(str.length);
    for (let i = 0; i < str.length; i += 1) {
      out[i] = str.charCodeAt(i) & 0xff;
    }
    return out;
  }

  function computeBytesFnv1a(data, fileSize) {
    const actualSize = typeof fileSize === "number" ? fileSize : data.length;
    let sampled = data;
    if (data.length > FULL_HASH_LIMIT) {
      sampled = new Uint8Array(EDGE_CHUNK_BYTES * 2);
      sampled.set(data.subarray(0, EDGE_CHUNK_BYTES), 0);
      sampled.set(data.subarray(data.length - EDGE_CHUNK_BYTES), EDGE_CHUNK_BYTES);
    }
    let h = fnv1aUpdate(FNV_OFFSET, sampled);
    h = fnv1aUpdate(h, encodeAscii(":" + String(actualSize)));
    return h.toString(16).padStart(16, "0");
  }

  async function computeFileFingerprint(file) {
    const size = file.size;
    let sampled;
    if (size <= FULL_HASH_LIMIT) {
      sampled = new Uint8Array(await file.arrayBuffer());
    } else {
      const head = new Uint8Array(await file.slice(0, EDGE_CHUNK_BYTES).arrayBuffer());
      const tail = new Uint8Array(await file.slice(size - EDGE_CHUNK_BYTES, size).arrayBuffer());
      sampled = new Uint8Array(head.length + tail.length);
      sampled.set(head, 0);
      sampled.set(tail, head.length);
    }
    return {
      file_size: size,
      edge_fnv1a_hex: computeBytesFnv1a(sampled, size),
    };
  }

  CA.fingerprint = {
    FULL_HASH_LIMIT,
    EDGE_CHUNK_BYTES,
    computeBytesFnv1a,
    computeFileFingerprint,
  };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
