"use strict";

((CA) => {
  let mediaEl = null;
  let objectUrl = null;
  let docRef = null;
  let currentRate = 1.0;

  function formatTimestamp(ms) {
    const totalSec = Math.max(0, Math.floor(ms / 1000));
    const hrs = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    const mm = String(mins).padStart(2, "0");
    const ss = String(secs).padStart(2, "0");
    return hrs > 0 ? String(hrs) + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function buildExternalJumpUrl(sourceUrl, ms) {
    if (!sourceUrl || !/^https?:\/\//i.test(sourceUrl)) return null;
    const sec = Math.max(0, Math.floor(ms / 1000));
    try {
      const parsed = new URL(sourceUrl);
      parsed.searchParams.set("t", String(sec));
      return parsed.toString();
    } catch (_err) {
      return null;
    }
  }

  function updateStatus(text) {
    const el = document.getElementById("player-status");
    if (el) el.textContent = text;
  }

  function mountLocalFile(file) {
    const stage = document.getElementById("drop-zone");
    const controls = document.getElementById("player-controls");
    if (!stage || !docRef) return;
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = URL.createObjectURL(file);
    const isAudio =
      docRef.source_kind === "local_audio" || Boolean(file.type && file.type.startsWith("audio/"));
    mediaEl = document.createElement(isAudio ? "audio" : "video");
    mediaEl.className = "media-el";
    mediaEl.controls = true;
    mediaEl.src = objectUrl;
    mediaEl.playbackRate = currentRate;
    while (stage.firstChild) stage.removeChild(stage.firstChild);
    stage.appendChild(mediaEl);
    if (controls) controls.classList.remove("hidden");
    const badge = document.getElementById("rate-display");
    if (badge) badge.textContent = currentRate.toFixed(2) + "x";
    updateStatus("已挂载本地媒体: " + (file.name || "media"));
  }

  async function matchFileList(fileList) {
    if (!docRef || !fileList || fileList.length === 0) return;
    const targetFp = docRef.fingerprint || {};
    const targetName = docRef.media_filename || "";
    const files = Array.from(fileList);
    for (let i = 0; i < files.length; i += 1) {
      const f = files[i];
      if (targetFp.file_size > 0 && f.size !== targetFp.file_size) continue;
      if (targetFp.edge_fnv1a_hex && CA.fingerprint) {
        const computed = await CA.fingerprint.computeFileFingerprint(f);
        if (computed.edge_fnv1a_hex === targetFp.edge_fnv1a_hex) {
          mountLocalFile(f);
          return;
        }
      } else if (targetName && f.name === targetName) {
        mountLocalFile(f);
        return;
      }
    }
    if (files.length === 1) {
      mountLocalFile(files[0]);
      return;
    }
    updateStatus("未在所选目录中匹配到相同指纹的媒体文件，可直接拖入单个媒体文件。");
  }

  function seekTo(ms) {
    if (mediaEl) {
      const targetSec = Math.max(0, ms / 1000);
      const applySeek = () => {
        mediaEl.currentTime = targetSec;
        mediaEl.play().catch(() => {
          updateStatus("已跳转到 " + formatTimestamp(ms) + "，请点击播放按钮继续。");
        });
      };
      if (mediaEl.readyState >= 1) applySeek();
      else mediaEl.addEventListener("loadedmetadata", applySeek, { once: true });
      return;
    }
    if (docRef && docRef.source_url) {
      const url = buildExternalJumpUrl(docRef.source_url, ms);
      if (url) {
        window.open(url, "_blank", "noopener,noreferrer");
        return;
      }
    }
    updateStatus("已定位到 " + formatTimestamp(ms) + "（拖入本地媒体文件即可页内直接播放）。");
  }

  function changeRate(delta) {
    if (!mediaEl) return;
    currentRate = Math.min(2.5, Math.max(0.75, Math.round((currentRate + delta) * 100) / 100));
    mediaEl.playbackRate = currentRate;
    const badge = document.getElementById("rate-display");
    if (badge) badge.textContent = currentRate.toFixed(2) + "x";
  }

  function renderUnmountedCover() {
    const stage = document.getElementById("drop-zone");
    if (!stage || !docRef) return;
    if (docRef.keyframes && docRef.keyframes.length > 0) {
      const img = document.createElement("img");
      img.className = "cover-img";
      img.src = docRef.keyframes[0].webp_base64;
      img.alt = docRef.title || "Video cover";
      stage.insertBefore(img, stage.firstChild);
    }
    const isFileProto = window.location && window.location.protocol === "file:";
    if (docRef.source_url && isFileProto) {
      updateStatus("当前处于 file:// 模式：点击任意句子可跳转原网页时间戳，或拖入本地视频升级为页内播放。");
    } else if (docRef.media_filename) {
      updateStatus("拖入本地媒体文件 (" + docRef.media_filename + ") 到此处即可精准秒跳播放。");
    }
  }

  function handleKeydown(ev) {
    const tgt = ev.target;
    const isEditing =
      tgt && (/INPUT|TEXTAREA|SELECT/.test(tgt.tagName || "") || tgt.isContentEditable);
    if (!mediaEl || isEditing || ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (ev.code === "Space" || ev.key === "k" || ev.key === "K") {
      ev.preventDefault();
      if (mediaEl.paused) mediaEl.play().catch(() => {});
      else mediaEl.pause();
    } else if (ev.key === "j" || ev.key === "J") {
      mediaEl.currentTime = Math.max(0, mediaEl.currentTime - 5);
    } else if (ev.key === "l" || ev.key === "L") {
      const nextTime = mediaEl.currentTime + 5;
      mediaEl.currentTime = Number.isFinite(mediaEl.duration)
        ? Math.min(mediaEl.duration, nextTime)
        : nextTime;
    }
  }

  function bindFilePickers() {
    const fileInput = document.getElementById("file-input");
    const dirInput = document.getElementById("dir-input");
    const dropZone = document.getElementById("drop-zone");
    if (fileInput) {
      fileInput.addEventListener("change", (ev) => {
        if (ev.target && ev.target.files && ev.target.files[0]) mountLocalFile(ev.target.files[0]);
      });
    }
    if (dirInput) {
      dirInput.addEventListener("change", (ev) => {
        if (ev.target && ev.target.files) matchFileList(ev.target.files);
      });
    }
    if (dropZone) {
      dropZone.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        dropZone.classList.add("dragover");
      });
      dropZone.addEventListener("dragleave", () => dropZone.classList.remove("dragover"));
      dropZone.addEventListener("drop", (ev) => {
        ev.preventDefault();
        dropZone.classList.remove("dragover");
        if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length > 0) {
          matchFileList(ev.dataTransfer.files);
        }
      });
    }
  }

  function bindDirectoryAndRateControls() {
    const fsBtn = document.getElementById("fs-picker-btn");
    if (fsBtn && window.isSecureContext && "showDirectoryPicker" in window) {
      fsBtn.classList.remove("hidden");
      fsBtn.addEventListener("click", async () => {
        try {
          const handle = await window.showDirectoryPicker();
          const collected = [];
          for await (const entry of handle.values()) {
            if (entry.kind === "file") collected.push(await entry.getFile());
          }
          await matchFileList(collected);
        } catch (_err) {
          updateStatus("已取消目录选择或浏览器拒绝权限。");
        }
      });
    }
    const downBtn = document.getElementById("rate-down-btn");
    const upBtn = document.getElementById("rate-up-btn");
    if (downBtn) downBtn.addEventListener("click", () => changeRate(-0.25));
    if (upBtn) upBtn.addEventListener("click", () => changeRate(0.25));
  }

  function initPlayer(doc) {
    docRef = doc;
    renderUnmountedCover();
    bindFilePickers();
    bindDirectoryAndRateControls();
    document.addEventListener("keydown", handleKeydown);
  }

  CA.player = { formatTimestamp, buildExternalJumpUrl, initPlayer, seekTo };
})(
  typeof window !== "undefined"
    ? (window.ClipAtlas = window.ClipAtlas || {})
    : (globalThis.ClipAtlas = globalThis.ClipAtlas || {})
);
