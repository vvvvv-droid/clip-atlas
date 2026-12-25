"""Comprehensive v0.3.0 E2E, Subtitle Readability Pacing Stress, Visual QA & Real Speech Tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from clip_atlas.render import audit_html
from playwright.sync_api import Browser, Page, Playwright, expect, sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.server import ClipAtlasStudioServer, create_server

DEFAULT_SCREENSHOT_DIR = PROJECT_ROOT / "docs" / "screenshots"
DEMO_VIDEO_PATH = Path(r"E:\chanwu\03_视频与多媒体工具\clip-atlas-demo\3b1b_llm_briefly.mp4")
TEST_SECRET_KEY = "sk-test-never-leak-clipatlas-99999"

SAMPLE_VTT = """WEBVTT

00:00:00.000 --> 00:00:04.000
欢迎来到大语言模型快速入门
Welcome to a brief introduction to large language models

00:00:04.000 --> 00:00:09.000
核心原理是预测下一个最可能的词元
The core idea is predicting the next most likely token

00:00:09.000 --> 00:00:14.000
注意力机制让词语之间能够交换上下文信息
Attention lets words exchange contextual information
"""

# Rich bilingual cues for deterministic readability pacing & visual overlay verification
PACING_TEST_CUES: list[tuple[int, str, str]] = [
    (
        101,
        "第1句：想象你偶然看到一段简短的电影剧本，描述人类与人工智能助手的对话。",
        "Cue 1: Imagine you happen across a short movie script between a person and their AI assistant.",
    ),
    (
        102,
        "第2句：剧本里保留了用户的提问，但人工智能助手的回答被撕掉了。",
        "Cue 2: The script has what the person asks, but the AI response has been torn off.",
    ),
    (
        103,
        "第3句：假设你有一台神奇的机器，能根据前文预测接下来最可能出现的词语。",
        "Cue 3: Suppose you have a magical machine that predicts what word comes next.",
    ),
    (
        104,
        "第4句：每次输出一个词元后再拼回原文，就能连续生成流畅完整的对话。",
        "Cue 4: Feeding each predicted token back in generates a complete coherent conversation.",
    ),
    (
        105,
        "第5句：注意力机制让句子中每个词都能与上下文自由交换关键语义信息。",
        "Cue 5: Attention allows every word in a sentence to exchange contextual meaning.",
    ),
    (
        106,
        "第6句：经过大规模文本训练后，模型便展现出令人惊叹的语言理解能力。",
        "Cue 6: After large-scale training, the model exhibits remarkable language understanding.",
    ),
]


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(body)


def _read_sse_events(
    url: str, *, max_events: int = 12, timeout: float = 10.0
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    req = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            events.append(json.loads(payload))
            if len(events) >= max_events:
                break
    return events


def _launch_browser(pw: Playwright) -> Browser:
    """Launch Playwright Chromium, falling back to cached Chromium or Win11 Edge."""
    default_exe = Path(pw.chromium.executable_path)
    if default_exe.is_file():
        return pw.chromium.launch(headless=True)

    search_roots: list[Path] = []
    env_browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_browsers:
        search_roots.append(Path(env_browsers))
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        search_roots.append(Path(local_app_data) / "ms-playwright")

    candidates: list[Path] = []
    for root in search_roots:
        if root.is_dir():
            candidates.extend(sorted(root.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True))
    for exe in candidates:
        if exe.is_file():
            return pw.chromium.launch(executable_path=str(exe), headless=True)

    return pw.chromium.launch(channel="msedge", headless=True)


def _start_isolated_server(tmp_path: Path) -> ClipAtlasStudioServer:
    server = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=PROJECT_ROOT / "ui",
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "output",
    )
    server.start_in_thread()
    return server


def _save_screenshot(target: Any, name: str, out_dir: Path, mirror_dir: Path | None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / name
    target.screenshot(path=str(path), animations="disabled")
    if mirror_dir is not None and mirror_dir.resolve() != out_dir.resolve():
        mirror_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, mirror_dir / name)
    return path


def _wait_overlay_sse_ready(overlay_page: Page, server: ClipAtlasStudioServer) -> None:
    """Ensure the overlay's EventSource connection is actively subscribed before publishing test cues."""
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        server.ctx.broadcaster.publish(
            {"type": "meter", "rms": 0.16, "peak": 0.45, "speaking": True, "silent_seconds": 0.0}
        )
        cls = overlay_page.get_by_test_id("overlay-audio-indicator").get_attribute("class") or ""
        if "is-speaking" in cls:
            return
        overlay_page.wait_for_timeout(80)
    raise AssertionError("Overlay SSE stream did not connect within timeout")


def _assert_overlay_strict_zero_overlap(overlay_page: Page, *, context_label: str) -> None:
    """Assert mathematical 0px bounding-box overlap between chrome, committed lines, and draft bar."""
    pill_box = overlay_page.get_by_test_id("overlay-pill").bounding_box()
    chrome_box = overlay_page.get_by_test_id("overlay-chrome").bounding_box()
    tb_box = overlay_page.get_by_test_id("overlay-toolbar").bounding_box()
    content_box = overlay_page.get_by_test_id("overlay-content").bounding_box()
    zh_box = overlay_page.get_by_test_id("overlay-zh").bounding_box()
    draft_box = overlay_page.get_by_test_id("overlay-draft-bar").bounding_box()

    assert pill_box and chrome_box and content_box and zh_box and draft_box, (
        f"[{context_label}] Missing core overlay boxes: pill={pill_box}, chrome={chrome_box}, "
        f"content={content_box}, zh={zh_box}, draft={draft_box}"
    )

    # 1. 3-band vertical stacking: chrome <= content <= draft_bar <= pill.bottom
    assert chrome_box["y"] + chrome_box["height"] <= content_box["y"] + 0.5, (
        f"[{context_label}] Chrome overlaps content! chrome={chrome_box}, content={content_box}"
    )
    assert content_box["y"] + content_box["height"] <= draft_box["y"] + 0.5, (
        f"[{context_label}] Content overlaps draft bar! content={content_box}, draft={draft_box}"
    )
    assert draft_box["y"] + draft_box["height"] <= pill_box["y"] + pill_box["height"] + 1.0, (
        f"[{context_label}] Draft bar clipped outside pill! draft={draft_box}, pill={pill_box}"
    )

    # 2. Visible text lines inside content must stack cleanly with 0px overlap and stay below toolbar & above draft bar
    ordered_text_ids = ["overlay-prev-2", "overlay-prev", "overlay-zh", "overlay-en"]
    visible_boxes: list[tuple[str, dict[str, float]]] = []
    for tid in ordered_text_ids:
        loc = overlay_page.get_by_test_id(tid)
        if loc.is_visible():
            box = loc.bounding_box()
            if box and box["height"] > 0:
                visible_boxes.append((tid, box))

    assert visible_boxes, f"[{context_label}] No visible subtitle text boxes!"
    first_tid, first_box = visible_boxes[0]
    last_tid, last_box = visible_boxes[-1]

    if tb_box and overlay_page.get_by_test_id("overlay-toolbar").is_visible():
        assert tb_box["y"] + tb_box["height"] <= first_box["y"] + 0.5, (
            f"[{context_label}] Toolbar overlaps {first_tid}! tb={tb_box}, text={first_box}"
        )
        assert tb_box["x"] + tb_box["width"] <= pill_box["x"] + pill_box["width"] + 1.0, (
            f"[{context_label}] Toolbar overflows pill horizontally! tb={tb_box}, pill={pill_box}"
        )
        # Check left chrome pills never collide horizontally with the hover toolbar
        for left_tid in ("overlay-lock-badge", "ov-return-live-btn", "overlay-state-pill"):
            left_loc = overlay_page.get_by_test_id(left_tid)
            if left_loc.is_visible():
                lbox = left_loc.bounding_box()
                if lbox and lbox["width"] > 0:
                    assert lbox["x"] + lbox["width"] <= tb_box["x"] + 1.0, (
                        f"[{context_label}] {left_tid} collides with toolbar! left={lbox}, tb={tb_box}"
                    )

    for idx in range(len(visible_boxes) - 1):
        upper_id, upper = visible_boxes[idx]
        lower_id, lower = visible_boxes[idx + 1]
        assert upper["y"] + upper["height"] <= lower["y"] + 0.5, (
            f"[{context_label}] {upper_id} overlaps {lower_id}! upper={upper}, lower={lower}"
        )

    assert last_box["y"] + last_box["height"] <= draft_box["y"] + 0.5, (
        f"[{context_label}] {last_tid} overlaps draft bar! text={last_box}, draft={draft_box}"
    )


# ---------------------------------------------------------------------------
# 1. API Health, Runtime Status, Release-Memory, v0.3.0 Settings & Exports
# ---------------------------------------------------------------------------


def test_api_health_runtime_settings_and_exports(tmp_path: Path) -> None:
    server = _start_isolated_server(tmp_path)
    base = server.base_url
    try:
        # 1) /api/health v0.3.0 contract
        code, health = _http_json(f"{base}/api/health")
        assert code == 200
        assert health["ok"] is True
        assert health["version"] == "0.3.0"
        assert health["asr_backend"] == "faster-whisper"
        assert float(health["memory_rss_mb"]) > 0.0
        assert "gpu_available" in health
        assert "cuda_ready" in health
        assert "cublas_available" in health
        assert "cuda_runtime_installed" in health
        assert health["cuda_runtime_source"] in {
            "bundle",
            "user_runtime",
            "venv",
            "toolkit",
            "none",
        }
        assert "cuda_runtime_mb" in health
        assert health["idle_unload_s"] == 120

        # 2) /api/runtime/status + /api/runtime/release-memory (idle 200)
        code, rt = _http_json(f"{base}/api/runtime/status")
        assert code == 200
        assert rt["ok"] is True
        assert float(rt["memory_rss_mb"]) > 0.0
        assert rt["asr_model_loaded"] is False
        assert rt["idle_unload_s"] == 120
        assert "cuda_ready" in rt and "ffmpeg_ok" in rt and "av_available" in rt

        code, rel = _http_json(f"{base}/api/runtime/release-memory", method="POST", payload={})
        assert code == 200
        assert rel["ok"] is True
        assert rel["asr_model_loaded"] is False
        assert float(rel["memory_rss_mb"]) >= 10.0, (
            f"Suspiciously low/fake RSS after release: {rel}"
        )

        # 3) Devices & Models
        code, devices_payload = _http_json(f"{base}/api/devices")
        assert code == 200 and devices_payload["ok"] is True
        assert isinstance(devices_payload["devices"], list)
        if sys.platform == "win32" and devices_payload["wasapi_available"]:
            assert any(d["is_loopback"] for d in devices_payload["devices"])

        code, models_payload = _http_json(f"{base}/api/models")
        assert code == 200 and models_payload["ok"] is True
        model_ids = {m["id"] for m in models_payload["models"]}
        assert {"tiny.en", "base.en", "small.en", "distil-medium.en", "large-v3-turbo"}.issubset(
            model_ids
        )
        assert (
            isinstance(models_payload["provider_presets"], list)
            and models_payload["provider_presets"]
        )

        # 4) Default Settings & Persistence (zero-lag live sync defaults)
        code, initial = _http_json(f"{base}/api/settings")
        assert code == 200
        assert initial["api_key"] == ""
        assert initial["api_key_set"] is False
        assert initial["chunk_seconds"] == pytest.approx(2.4, abs=0.05)
        assert initial["subtitle_mode"] == "fast"
        assert initial["reading_pace"] == "brisk"
        assert initial["min_hold_ms"] == 1800
        assert initial["overlay_lines"] == 2
        assert initial["idle_unload_s"] == 120

        code, saved = _http_json(
            f"{base}/api/settings",
            method="POST",
            payload={
                "asr_model": "small.en",
                "translator_mode": "free",
                "api_key": TEST_SECRET_KEY,
                "overlay_font_size": 24,
                "overlay_opacity": 0.9,
                "overlay_width": 1120,
                "overlay_lines": 3,
                "overlay_locked": True,
                "subtitle_mode": "fast",
                "reading_pace": "relaxed",
                "min_hold_ms": 2600,
                "idle_unload_s": 300,
                "hf_mirror": "on",
                "glossary": "token=词元\nembedding=词嵌入",
                "show_english": True,
                "theme": "dark",
            },
        )
        assert code == 200
        assert saved["asr_model"] == "small.en"
        assert saved["overlay_width"] == 1120
        assert saved["overlay_lines"] == 3
        assert saved["overlay_locked"] is True
        assert saved["subtitle_mode"] == "fast"
        assert saved["reading_pace"] == "relaxed"
        assert saved["min_hold_ms"] == 2600
        assert saved["idle_unload_s"] == 300
        assert "token=词元" in saved["glossary"]
        assert saved["api_key"] == ""
        assert saved["api_key_set"] is True
        assert TEST_SECRET_KEY not in json.dumps(saved)

        # Omitting api_key preserves stored secret
        code, updated = _http_json(
            f"{base}/api/settings",
            method="POST",
            payload={"overlay_font_size": 26, "api_key": "", "subtitle_mode": "steady"},
        )
        assert code == 200
        assert updated["api_key_set"] is True
        assert updated["overlay_font_size"] == 26
        assert updated["subtitle_mode"] == "steady"

        # 5) Start mock live stream -> release-memory returns 409 while running, SSE carries v0.3.0 fields
        code, started = _http_json(
            f"{base}/api/live/start",
            method="POST",
            payload={"source_mode": "mock", "mock_interval_ms": 60},
        )
        assert code == 200 and started["running"] is True

        code, busy_rel = _http_json(f"{base}/api/runtime/release-memory", method="POST", payload={})
        assert code == 409 and busy_rel["ok"] is False

        events = _read_sse_events(f"{base}/api/live/stream", max_events=12, timeout=10.0)
        event_types = {ev.get("type") for ev in events}
        assert "status" in event_types
        assert "settings" in event_types

        status_ev = next(ev for ev in events if ev.get("type") == "status")
        assert float(status_ev["memory_rss_mb"]) > 0.0
        assert "asr_model_loaded" in status_ev

        settings_ev = next(ev for ev in events if ev.get("type") == "settings")
        assert settings_ev["overlay_lines"] == 3
        assert settings_ev["reading_pace"] == "relaxed"
        assert settings_ev["subtitle_mode"] == "steady"
        assert settings_ev["min_hold_ms"] == 2600

        subtitles = [ev for ev in events if ev.get("type") == "subtitle"]
        assert subtitles, f"Expected subtitle SSE events, got: {events}"
        final_subs = [sub for sub in subtitles if sub.get("is_final")]
        assert any(
            sub.get("en") and sub.get("zh") and int(sub.get("reading_ms", 0)) >= 2400
            for sub in final_subs
        )

        code, stopped = _http_json(f"{base}/api/live/stop", method="POST", payload={})
        assert code == 200 and stopped["running"] is False

        # 6) Star, inline-edit, SRT & Markdown exports (0 secret leaks)
        code, hist = _http_json(f"{base}/api/live/history")
        assert code == 200 and hist["segments"]
        first_id = int(hist["segments"][0]["id"])

        code, star_res = _http_json(
            f"{base}/api/live/star",
            method="POST",
            payload={"id": first_id, "starred": True},
        )
        assert code == 200 and star_res["segment"]["starred"] is True

        code, edit_res = _http_json(
            f"{base}/api/live/edit",
            method="POST",
            payload={"id": first_id, "zh": "已手动校对的中文字幕重点句"},
        )
        assert code == 200
        assert edit_res["segment"]["zh"] == "已手动校对的中文字幕重点句"
        assert edit_res["segment"]["edited"] is True

        for fmt in ("srt", "md"):
            code, exp = _http_json(
                f"{base}/api/live/export-file",
                method="POST",
                payload={"format": fmt, "title": "API测试导出"},
            )
            assert code == 200 and exp["ok"] is True
            out_path = Path(exp["path"])
            assert out_path.is_file()
            content = out_path.read_text(encoding="utf-8")
            assert TEST_SECRET_KEY not in content
            assert "已手动校对的中文字幕重点句" in content

        # Explicitly clearing removes stored secret
        code, cleared = _http_json(
            f"{base}/api/settings",
            method="POST",
            payload={"clear_api_key": True},
        )
        assert code == 200 and cleared["api_key_set"] is False
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 2. Mathematical Subtitle Readability Pacing, Non-Overwriting Draft,
#    Hover-to-Freeze, History Scrubbing & Strict 0px Overlap (1/2/3-Line)
# ---------------------------------------------------------------------------


def test_overlay_mathematical_readability_pacing_hover_freeze_and_scrub(tmp_path: Path) -> None:
    server = _start_isolated_server(tmp_path)
    base = server.base_url

    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []

    try:
        # Configure deterministic fast test dwell (min_hold_ms=1500, balanced pace, 2-line default, steady mode)
        code, _ = _http_json(
            f"{base}/api/settings",
            method="POST",
            payload={
                "min_hold_ms": 1500,
                "reading_pace": "balanced",
                "subtitle_mode": "steady",
                "overlay_lines": 2,
                "show_english": True,
                "overlay_locked": False,
            },
        )
        assert code == 200

        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            context = browser.new_context(
                viewport={"width": 900, "height": 226}, device_scale_factor=2
            )
            try:
                overlay = context.new_page()
                overlay.on(
                    "console",
                    lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                )
                overlay.on("pageerror", lambda err: page_errors.append(str(err)))
                overlay.on(
                    "request",
                    lambda req: (
                        external_requests.append(req.url)
                        if req.url.startswith(("http://", "https://"))
                        and not req.url.startswith(base)
                        else None
                    ),
                )

                overlay.goto(f"{base}/overlay", wait_until="networkidle")
                expect(overlay.get_by_test_id("overlay-pill")).to_be_visible()
                expect(overlay.get_by_test_id("ov-lines-btn")).to_have_text("2行")

                # Keep pointer strictly outside the pill so hover-freeze is inactive during pacing measurement
                overlay.mouse.move(2, 2)
                _wait_overlay_sse_ready(overlay, server)

                # Attach high-precision MutationObserver recording every #ov-zh text change timestamp
                overlay.evaluate(
                    """() => {
                        window.__cueTimeline = [];
                        const el = document.getElementById('ov-zh');
                        const record = () => {
                            const txt = (el.textContent || '').trim();
                            if (!txt || txt.startsWith('等待') || txt.startsWith('正在')) return;
                            const last = window.__cueTimeline[window.__cueTimeline.length - 1];
                            if (!last || last.text !== txt) {
                                window.__cueTimeline.push({ text: txt, ts: performance.now() });
                            }
                        };
                        const obs = new MutationObserver(record);
                        obs.observe(el, { childList: true, characterData: true, subtree: true });
                        window.__cueObserver = obs;
                    }"""
                )

                # Publish 6 rapid bilingual cues 250ms apart, interleaving is_final=False drafts!
                draft_probe_checked = False
                for idx, (seg_id, zh_text, en_text) in enumerate(PACING_TEST_CUES):
                    if idx == 1:
                        # Measure committed #ov-zh box BEFORE draft arrives
                        zh_before = overlay.get_by_test_id("overlay-zh").bounding_box()
                        committed_before = overlay.get_by_test_id("overlay-zh").inner_text().strip()
                        assert zh_before and committed_before.startswith("第1句")

                        # Emit in-progress steady-mode draft (is_final=False)
                        server.ctx.broadcaster.publish(
                            {
                                "type": "subtitle",
                                "id": 9001,
                                "is_final": False,
                                "is_draft_only": True,
                                "en": "Live incoming English draft never overwrites committed Chinese",
                                "zh": "",
                                "reading_ms": 0,
                                "start_ms": 1200,
                                "end_ms": 1800,
                            }
                        )
                        overlay.wait_for_timeout(120)
                        expect(overlay.get_by_test_id("overlay-draft-text")).to_contain_text(
                            "Live incoming English draft never overwrites committed Chinese"
                        )
                        # Committed Chinese MUST remain untouched and 0px vertical shift!
                        committed_during = overlay.get_by_test_id("overlay-zh").inner_text().strip()
                        zh_during = overlay.get_by_test_id("overlay-zh").bounding_box()
                        assert committed_during == committed_before, (
                            f"Draft overwrote committed ZH! before={committed_before!r}, during={committed_during!r}"
                        )
                        assert zh_during and abs(zh_during["y"] - zh_before["y"]) <= 0.5, (
                            f"Draft shifted committed ZH vertically! before={zh_before}, during={zh_during}"
                        )
                        draft_probe_checked = True

                    server.ctx.broadcaster.publish(
                        {
                            "type": "subtitle",
                            "id": seg_id,
                            "is_final": True,
                            "is_draft_only": False,
                            "en": en_text,
                            "zh": zh_text,
                            "reading_ms": 1500,
                            "start_ms": idx * 1000,
                            "end_ms": (idx + 1) * 1000,
                            "translating": False,
                        }
                    )
                    if idx < len(PACING_TEST_CUES) - 1:
                        overlay.wait_for_timeout(250)

                assert draft_probe_checked is True

                # Verify queue backlog pill appeared while cues were buffered
                expect(overlay.get_by_test_id("overlay-state-pill")).to_contain_text(
                    "句缓冲", timeout=1500
                )

                # Wait for all 6 cues to drain naturally through SubtitleReadingBuffer
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第6句", timeout=16000)

                timeline = overlay.evaluate("() => window.__cueTimeline")
                expected_texts = [zh for _, zh, _ in PACING_TEST_CUES]
                observed_texts = [entry["text"] for entry in timeline]
                assert observed_texts == expected_texts, (
                    f"Cues dropped or reordered! expected={expected_texts}, observed={observed_texts}"
                )

                dwell_durations_ms = [
                    round(timeline[i + 1]["ts"] - timeline[i]["ts"], 1)
                    for i in range(len(timeline) - 1)
                ]
                min_dwell = min(dwell_durations_ms)
                assert min_dwell >= 900.0, (
                    f"Subtitle flashed too fast (< 900ms)! dwell_durations_ms={dwell_durations_ms}"
                )

                # Verify 2-line rolling history shows Cue 5 cleanly above Cue 6
                expect(overlay.get_by_test_id("overlay-prev")).to_contain_text("第5句")

                # Verify seamless in-place refinement (merged=True, same ID=106 -> no duplication!)
                hist_len_before_merge = overlay.evaluate(
                    "() => window.__clipAtlasOverlayBuffer.history.length"
                )
                refined_zh = (
                    "第6句：经过大规模文本训练后，模型便展现出令人惊叹的语言理解与推理能力。"
                )
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 106,
                        "is_final": True,
                        "merged": True,
                        "en": PACING_TEST_CUES[-1][2] + " and reasoning.",
                        "zh": refined_zh,
                        "reading_ms": 1500,
                        "start_ms": 5000,
                        "end_ms": 6800,
                        "translating": False,
                    }
                )
                expect(overlay.get_by_test_id("overlay-zh")).to_have_text(refined_zh, timeout=2000)
                hist_len_after_merge = overlay.evaluate(
                    "() => window.__clipAtlasOverlayBuffer.history.length"
                )
                assert hist_len_after_merge == hist_len_before_merge, (
                    f"In-place merge duplicated history cue! before={hist_len_before_merge}, after={hist_len_after_merge}"
                )

                # --- Hover-to-Freeze Test ---
                overlay.get_by_test_id("overlay-pill").hover()
                overlay.wait_for_timeout(150)
                expect(overlay.get_by_test_id("overlay-state-pill")).to_contain_text("已定格")

                # Publish 2 more cues while pointer is hovering over pill
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 107,
                        "is_final": True,
                        "en": "Cue 7 arrives while hovered.",
                        "zh": "第7句：悬停定格期间到达的新字幕，应先进入队列缓冲。",
                        "reading_ms": 1500,
                        "start_ms": 7000,
                        "end_ms": 8000,
                    }
                )
                overlay.wait_for_timeout(200)
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 108,
                        "is_final": True,
                        "en": "Cue 8 also queues safely while hovered.",
                        "zh": "第8句：继续在悬停期间排队，绝不打断正在阅读的句子。",
                        "reading_ms": 1500,
                        "start_ms": 8000,
                        "end_ms": 9000,
                    }
                )

                # Hold hover longer than min_hold_ms (1700ms > 1500ms) -> displayed text MUST stay rock-steady!
                overlay.wait_for_timeout(1700)
                expect(overlay.get_by_test_id("overlay-zh")).to_have_text(refined_zh)
                expect(overlay.get_by_test_id("overlay-state-pill")).to_contain_text("+2")
                pending_while_hover = overlay.evaluate(
                    "() => window.__clipAtlasOverlayBuffer.pendingQueue.length"
                )
                assert pending_while_hover == 2

                # Move mouse away -> queue resumes smoothly: Cue 7 first (>= 900ms dwell), then Cue 8!
                overlay.mouse.move(2, 2)
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第7句", timeout=2000)
                t_cue7 = time.monotonic()
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第8句", timeout=5000)
                cue7_dwell_ms = (time.monotonic() - t_cue7) * 1000.0
                assert cue7_dwell_ms >= 900.0, (
                    f"Post-hover resume cue7 flashed in {cue7_dwell_ms:.1f}ms"
                )

                # --- Manual Pause Button (⏸ / ▶) Test ---
                overlay.get_by_test_id("overlay-pill").hover()
                overlay.wait_for_timeout(120)
                overlay.get_by_test_id("ov-pause-btn").click()
                expect(overlay.get_by_test_id("ov-pause-btn")).to_have_text("▶")
                overlay.mouse.move(2, 2)
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 109,
                        "is_final": True,
                        "en": "Cue 9 arrives while manually paused.",
                        "zh": "第9句：手动定格期间排队，点击继续后再平稳呈现。",
                        "reading_ms": 1500,
                        "start_ms": 9000,
                        "end_ms": 10000,
                    }
                )
                overlay.wait_for_timeout(1600)
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第8句")
                expect(overlay.get_by_test_id("overlay-state-pill")).to_contain_text("已定格 (+1)")

                overlay.get_by_test_id("overlay-pill").hover()
                overlay.get_by_test_id("ov-pause-btn").click()
                expect(overlay.get_by_test_id("ov-pause-btn")).to_have_text("⏸")
                overlay.mouse.move(2, 2)
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第9句", timeout=3000)

                # --- History Scrubbing: ◀ Button, Mouse Wheel Up, Global Hotkey & 回最新 ---
                overlay.get_by_test_id("overlay-pill").hover()
                overlay.wait_for_timeout(120)
                overlay.get_by_test_id("ov-prev-btn").click()
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第8句")
                expect(overlay.get_by_test_id("ov-return-live-btn")).to_be_visible()
                expect(overlay.get_by_test_id("ov-return-live-btn")).to_contain_text("回看 -1")

                # Mouse wheel up scrubs back another cue (-2 -> Cue 7)
                overlay.wait_for_timeout(110)
                pill_box = overlay.get_by_test_id("overlay-pill").bounding_box()
                assert pill_box
                overlay.mouse.move(
                    pill_box["x"] + pill_box["width"] / 2, pill_box["y"] + pill_box["height"] / 2
                )
                overlay.mouse.wheel(0, -120)
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第7句")
                expect(overlay.get_by_test_id("ov-return-live-btn")).to_contain_text("回看 -2")

                # Global Win32 hotkey event Alt+Shift+Up scrubs back even further (-3 -> Cue 6)
                overlay.evaluate(
                    "() => window.dispatchEvent(new CustomEvent('clipatlas-overlay-history', { detail: { direction: 'prev' } }))"
                )
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第6句")
                expect(overlay.get_by_test_id("ov-return-live-btn")).to_contain_text("回看 -3")

                # Clicking ▶ advances one step (-2 -> Cue 7)
                overlay.get_by_test_id("ov-next-btn").click()
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第7句")
                expect(overlay.get_by_test_id("ov-return-live-btn")).to_contain_text("回看 -2")

                # Clicking 回最新 snaps immediately back to Cue 9 and hides return pill
                overlay.get_by_test_id("ov-return-live-btn").click()
                expect(overlay.get_by_test_id("overlay-zh")).to_contain_text("第9句")
                expect(overlay.get_by_test_id("ov-return-live-btn")).to_be_hidden()

                # --- Strict 0px Overlap Audit Across ALL 3 Line Modes (1行, 2行, 3行) + Active Draft + Hover ---
                # Inject an active bottom draft so we audit ALL 3 vertical bands simultaneously
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 9002,
                        "is_final": False,
                        "is_draft_only": True,
                        "en": "Next incoming live speech draft bar geometry audit...",
                        "zh": "",
                        "reading_ms": 0,
                    }
                )
                expect(overlay.get_by_test_id("overlay-draft-text")).to_contain_text(
                    "Next incoming live speech"
                )

                # Mode A: 2行 (default) at native 900x226 AND compact 680x226
                overlay.set_viewport_size({"width": 900, "height": 226})
                overlay.get_by_test_id("overlay-pill").hover()
                overlay.wait_for_timeout(160)
                expect(overlay.get_by_test_id("ov-lines-btn")).to_have_text("2行")
                expect(overlay.get_by_test_id("overlay-prev")).to_be_visible()
                expect(overlay.get_by_test_id("overlay-prev-2")).to_be_hidden()
                _assert_overlay_strict_zero_overlap(
                    overlay, context_label="2行-900x226-hover+draft"
                )

                overlay.set_viewport_size({"width": 680, "height": 226})
                overlay.get_by_test_id("overlay-pill").hover()
                overlay.wait_for_timeout(160)
                _assert_overlay_strict_zero_overlap(
                    overlay, context_label="2行-680x226-compact-hover+draft"
                )

                # Mode B: 3行 at native 900x284
                overlay.set_viewport_size({"width": 900, "height": 284})
                overlay.get_by_test_id("ov-lines-btn").click()
                expect(overlay.get_by_test_id("ov-lines-btn")).to_have_text("3行")
                expect(overlay.get_by_test_id("overlay-prev-2")).to_be_visible()
                expect(overlay.get_by_test_id("overlay-prev")).to_be_visible()
                overlay.get_by_test_id("overlay-pill").hover()
                overlay.wait_for_timeout(160)
                _assert_overlay_strict_zero_overlap(
                    overlay, context_label="3行-900x284-hover+draft"
                )

                # Mode C: 1行 at native 900x168
                overlay.set_viewport_size({"width": 900, "height": 168})
                overlay.get_by_test_id("ov-lines-btn").click()
                expect(overlay.get_by_test_id("ov-lines-btn")).to_have_text("1行")
                expect(overlay.get_by_test_id("overlay-prev")).to_be_hidden()
                expect(overlay.get_by_test_id("overlay-prev-2")).to_be_hidden()
                overlay.get_by_test_id("overlay-pill").hover()
                overlay.wait_for_timeout(160)
                _assert_overlay_strict_zero_overlap(
                    overlay, context_label="1行-900x168-hover+draft"
                )

                print(
                    f"\n[READABILITY PACING QA] 6/6 cues FIFO in order | dwell_ms={dwell_durations_ms} "
                    f"(min={min_dwell:.1f}ms >= 900ms) | post_hover_dwell={cue7_dwell_ms:.1f}ms | "
                    f"draft_overwrite=0 | 1/2/3-line overlap=0px"
                )

                assert not console_errors, f"Console errors: {console_errors}"
                assert not page_errors, f"Page errors: {page_errors}"
                assert not external_requests, f"External requests: {external_requests}"
            finally:
                context.close()
                browser.close()
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 3. Full Main UI + Settings + Runtime Card + Tab 2 Atlas + 8 Visual QA Screenshots
# ---------------------------------------------------------------------------


def test_desktop_ui_main_and_overlay_e2e_with_screenshots(tmp_path: Path) -> None:
    server = _start_isolated_server(tmp_path)
    base = server.base_url
    screenshot_dir = Path(
        os.environ.get("CLIP_ATLAS_SCREENSHOT_DIR", str(DEFAULT_SCREENSHOT_DIR))
    ).resolve()
    mirror_env = os.environ.get("CLIP_ATLAS_SCREENSHOT_MIRROR_DIR", "").strip()
    mirror_dir = Path(mirror_env).resolve() if mirror_env else None

    vtt_file = tmp_path / "sample_bilingual.vtt"
    vtt_file.write_text(SAMPLE_VTT, encoding="utf-8")

    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []

    def _attach_watchers(page: Page, label: str) -> None:
        page.on(
            "console",
            lambda msg: (
                console_errors.append(f"[{label}] {msg.text}") if msg.type == "error" else None
            ),
        )
        page.on("pageerror", lambda err: page_errors.append(f"[{label}] {err}"))
        page.on(
            "request",
            lambda req: (
                external_requests.append(f"[{label}] {req.url}")
                if req.url.startswith(("http://", "https://")) and not req.url.startswith(base)
                else None
            ),
        )

    try:
        # Store fake secret key to prove 0 leaks across SRT / Markdown / ClipAtlas HTML exports
        _http_json(
            f"{base}/api/settings",
            method="POST",
            payload={"api_key": TEST_SECRET_KEY, "min_hold_ms": 1500},
        )

        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            context = browser.new_context(
                viewport={"width": 1120, "height": 780},
                device_scale_factor=2,
            )
            try:
                page = context.new_page()
                _attach_watchers(page, "main")
                page.goto(f"{base}/", wait_until="networkidle")

                expect(page.get_by_test_id("live-toggle-btn")).to_be_visible()
                expect(page.get_by_test_id("perf-pill")).to_be_visible()
                expect(page.get_by_test_id("perf-pill")).to_contain_text("MB")
                expect(page.get_by_test_id("quick-pace-btn")).to_be_visible()
                expect(page.get_by_test_id("tab-live")).to_have_attribute("aria-selected", "true")

                # Open floating subtitle overlay page at native 2-line Win11 geometry (900x226)
                overlay_page = context.new_page()
                overlay_page.set_viewport_size({"width": 900, "height": 226})
                _attach_watchers(overlay_page, "overlay")
                overlay_page.goto(f"{base}/overlay", wait_until="networkidle")
                expect(overlay_page.get_by_test_id("overlay-pill")).to_be_visible()
                overlay_page.mouse.move(2, 2)
                _wait_overlay_sse_ready(overlay_page, server)

                # Trigger offline mock SSE live bilingual translation stream for realistic main feed
                code, start_res = _http_json(
                    f"{base}/api/live/start",
                    method="POST",
                    payload={"source_mode": "mock", "mock_interval_ms": 160},
                )
                assert code == 200 and start_res["running"] is True

                # Wait until at least 3 finalized bilingual cues populate main UI
                expect(page.locator(".sub-item:not(.is-draft)")).not_to_have_count(0, timeout=8000)
                page.wait_for_timeout(1400)
                expect(overlay_page.get_by_test_id("overlay-zh")).not_to_contain_text(
                    "等待英文视频音频"
                )

                # Broadcast active audio meter -> verify main equalizer + overlay indicator animate
                server.ctx.broadcaster.publish(
                    {
                        "type": "meter",
                        "rms": 0.16,
                        "peak": 0.48,
                        "speaking": True,
                        "silent_seconds": 0.0,
                    }
                )
                page.wait_for_timeout(120)
                expect(page.get_by_test_id("live-meter")).to_have_class(
                    re.compile(r"\bis-speaking\b")
                )
                eq_heights = page.locator("#live-meter .eq-bar").evaluate_all(
                    "els => els.map(e => parseFloat(getComputedStyle(e).height))"
                )
                assert max(eq_heights) > 6.0, f"Equalizer bars did not animate: {eq_heights}"
                expect(overlay_page.get_by_test_id("overlay-audio-indicator")).to_have_class(
                    re.compile(r"\bis-speaking\b")
                )

                # Stop mock stream cleanly so cues stay deterministic for overlay visual shots & edits
                _http_json(f"{base}/api/live/stop", method="POST", payload={})
                page.wait_for_timeout(200)

                # --- Overlay Visual Showcase Screenshots (6, 7, 8) with Clean Coherent Cues ---
                # Reset overlay buffer cleanly and hydrate 3 crisp 3B1B sentences so screenshots look flagship
                server.ctx.broadcaster.publish({"type": "clear"})
                overlay_page.wait_for_timeout(120)
                overlay_page.evaluate(
                    """(cues) => {
                        window.__clipAtlasOverlayBuffer.hydrateHistory(cues);
                    }""",
                    [
                        {
                            "id": 501,
                            "is_final": True,
                            "en": "Imagine you happen across a short movie script between a person and their AI assistant.",
                            "zh": "想象一下，您偶然看到一段简短的电影剧本，描述了一个人和他们的人工智能助手之间的场景。",
                            "reading_ms": 3800,
                        },
                        {
                            "id": 502,
                            "is_final": True,
                            "en": "The script has what the person asks the AI, but the AI's response has been torn off.",
                            "zh": "剧本里保留了用户的提问，但人工智能助手的回答已经被撕掉了。",
                            "reading_ms": 3600,
                        },
                        {
                            "id": 503,
                            "is_final": True,
                            "en": "Suppose you have a magical machine that can take any text and predict what word comes next.",
                            "zh": "假设您有一台神奇的机器，可以输入任意文本并预测接下来最可能出现的词元。",
                            "reading_ms": 4200,
                        },
                    ],
                )
                server.ctx.broadcaster.publish(
                    {
                        "type": "meter",
                        "rms": 0.17,
                        "peak": 0.46,
                        "speaking": True,
                        "silent_seconds": 0.0,
                    }
                )
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 504,
                        "is_final": False,
                        "is_draft_only": True,
                        "en": "You could then finish the script by feeding in what you have...",
                        "zh": "",
                        "reading_ms": 0,
                    }
                )
                overlay_page.mouse.move(2, 2)
                overlay_page.wait_for_timeout(200)

                # Screenshot 6: Default 2-line smooth rolling overlay + quiet bottom live-draft line
                expect(overlay_page.get_by_test_id("overlay-prev")).to_be_visible()
                expect(overlay_page.get_by_test_id("overlay-zh")).to_contain_text("神奇的机器")
                expect(overlay_page.get_by_test_id("overlay-draft-text")).to_contain_text(
                    "You could then finish"
                )
                _assert_overlay_strict_zero_overlap(
                    overlay_page, context_label="shot06-2line-rolling-draft"
                )
                _save_screenshot(
                    overlay_page,
                    "06_overlay_2line_rolling_draft.png",
                    screenshot_dir,
                    mirror_dir,
                )

                # Screenshot 7: Hover-frozen overlay with queue pill (+2), full toolbar (◀/▶, ⏸, pace, 2行), 0px overlap
                overlay_page.get_by_test_id("overlay-pill").hover()
                overlay_page.wait_for_timeout(160)
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 504,
                        "is_final": True,
                        "en": "You could then finish the script by feeding in what you have to the machine.",
                        "zh": "然后，您可以把现有内容输入机器，一步步补全整段对话剧本。",
                        "reading_ms": 3400,
                    }
                )
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 505,
                        "is_final": True,
                        "en": "That simple next-word prediction loop is the foundation of modern LLMs.",
                        "zh": "这种看似简单的下一词预测循环，正是现代大语言模型的核心基石。",
                        "reading_ms": 3600,
                    }
                )
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 506,
                        "is_final": False,
                        "is_draft_only": True,
                        "en": "Attention layers let every token gather context from earlier words...",
                        "zh": "",
                        "reading_ms": 0,
                    }
                )
                overlay_page.wait_for_timeout(220)
                expect(overlay_page.get_by_test_id("overlay-toolbar")).to_be_visible()
                expect(overlay_page.get_by_test_id("overlay-state-pill")).to_contain_text(
                    "已定格 (+2)"
                )
                _assert_overlay_strict_zero_overlap(
                    overlay_page, context_label="shot07-hover-freeze-toolbar"
                )
                _save_screenshot(
                    overlay_page,
                    "07_overlay_hover_freeze_toolbar.png",
                    screenshot_dir,
                    mirror_dir,
                )

                # Test interactive overlay controls: pace toggle (实时 -> 标准 -> 慢读 -> 实时), font A+/A-, opacity, bilingual, width, lock
                overlay_page.get_by_test_id("ov-pace-btn").click()
                expect(overlay_page.get_by_test_id("ov-pace-btn")).to_contain_text("标准")
                overlay_page.get_by_test_id("ov-pace-btn").click()
                expect(overlay_page.get_by_test_id("ov-pace-btn")).to_contain_text("慢读")
                overlay_page.get_by_test_id("ov-pace-btn").click()
                expect(overlay_page.get_by_test_id("ov-pace-btn")).to_contain_text("实时")

                overlay_page.locator("#ov-font-inc").click()
                expect(overlay_page.get_by_test_id("overlay-zh")).to_have_css("font-size", "24px")
                overlay_page.locator("#ov-font-dec").click()
                expect(overlay_page.get_by_test_id("overlay-zh")).to_have_css("font-size", "22px")

                overlay_page.locator("#ov-bilingual-btn").click()
                expect(overlay_page.get_by_test_id("overlay-en")).to_be_hidden()
                overlay_page.locator("#ov-bilingual-btn").click()
                expect(overlay_page.get_by_test_id("overlay-en")).to_be_visible()

                # Switch to 3-line comfortable reading mode + history scrub `回看 -1 · 回最新` for Screenshot 8
                overlay_page.set_viewport_size({"width": 900, "height": 284})
                overlay_page.get_by_test_id("ov-lines-btn").click()
                expect(overlay_page.get_by_test_id("ov-lines-btn")).to_have_text("3行")

                # Hydrate 4 cues and scrub back -1 so all 3 lines (prev-2, prev, current) + return-live pill show!
                overlay_page.evaluate(
                    """(cues) => {
                        window.__clipAtlasOverlayBuffer.hydrateHistory(cues);
                    }""",
                    [
                        {
                            "id": 601,
                            "is_final": True,
                            "en": "Imagine you happen across a short movie script between a person and their AI assistant.",
                            "zh": "想象一下，您偶然看到一段简短的电影剧本，描述了人类与人工智能助手的对话。",
                            "reading_ms": 3800,
                        },
                        {
                            "id": 602,
                            "is_final": True,
                            "en": "The script has what the person asks the AI, but the AI's response has been torn off.",
                            "zh": "剧本里保留了用户的提问，但人工智能助手的回答已经被撕掉了。",
                            "reading_ms": 3600,
                        },
                        {
                            "id": 603,
                            "is_final": True,
                            "en": "Suppose you have a magical machine that can take any text and predict what word comes next.",
                            "zh": "假设您有一台神奇的机器，可以输入任意文本并预测接下来最可能出现的词元。",
                            "reading_ms": 4200,
                        },
                        {
                            "id": 604,
                            "is_final": True,
                            "en": "You could then finish the script by feeding in what you have to the machine.",
                            "zh": "然后，您可以把现有内容输入机器，一步步补全整段对话剧本。",
                            "reading_ms": 3500,
                        },
                    ],
                )
                overlay_page.get_by_test_id("overlay-pill").hover()
                overlay_page.wait_for_timeout(120)
                overlay_page.get_by_test_id("ov-prev-btn").click()
                overlay_page.wait_for_timeout(180)
                expect(overlay_page.get_by_test_id("overlay-prev-2")).to_be_visible()
                expect(overlay_page.get_by_test_id("overlay-prev")).to_be_visible()
                expect(overlay_page.get_by_test_id("ov-return-live-btn")).to_be_visible()
                expect(overlay_page.get_by_test_id("ov-return-live-btn")).to_contain_text("回看 -1")
                _assert_overlay_strict_zero_overlap(
                    overlay_page, context_label="shot08-3line-history-scrub"
                )
                _save_screenshot(
                    overlay_page,
                    "08_overlay_3line_history_scrub.png",
                    screenshot_dir,
                    mirror_dir,
                )

                # Snap back to live, verify lock sync across windows, then reset to 2-line unlocked
                overlay_page.get_by_test_id("ov-return-live-btn").click()
                expect(overlay_page.get_by_test_id("ov-return-live-btn")).to_be_hidden()
                overlay_page.get_by_test_id("ov-lock-btn").click()
                expect(overlay_page.get_by_test_id("overlay-lock-badge")).to_be_visible()
                expect(page.get_by_test_id("overlay-lock-btn")).to_have_attribute(
                    "aria-pressed", "true"
                )
                page.get_by_test_id("overlay-lock-btn").click()
                expect(page.get_by_test_id("overlay-lock-btn")).to_have_attribute(
                    "aria-pressed", "false"
                )
                expect(overlay_page.get_by_test_id("overlay-lock-badge")).to_be_hidden()

                # --- Main Window: Quick Pace, Star, Search Filter, Inline Edit, Exports ---
                # Clear synthetic overlay-showcase events cleanly, then run fresh mock stream for main UI shots
                _http_json(f"{base}/api/live/clear", method="POST", payload={})
                page.wait_for_timeout(120)
                code, _ = _http_json(
                    f"{base}/api/live/start",
                    method="POST",
                    payload={"source_mode": "mock", "mock_interval_ms": 120},
                )
                assert code == 200
                expect(page.locator(".sub-item:not(.is-draft)")).not_to_have_count(0, timeout=8000)
                page.wait_for_timeout(1000)
                # Explicitly verify mid-sentence in-flight draft is pruned cleanly to 0 on /api/live/stop
                server.ctx.broadcaster.publish(
                    {
                        "type": "subtitle",
                        "id": 9901,
                        "is_final": False,
                        "is_draft_only": True,
                        "en": "In-flight draft before user clicks stop...",
                        "zh": "",
                        "reading_ms": 0,
                    }
                )
                expect(page.locator(".sub-item.is-draft")).to_have_count(1, timeout=2000)
                _http_json(f"{base}/api/live/stop", method="POST", payload={})
                expect(page.locator(".sub-item.is-draft")).to_have_count(0, timeout=3000)

                final_rows = page.locator(".sub-item:not(.is-draft)")
                row_count = final_rows.count()
                total_rows = page.locator(".sub-item").count()
                assert total_rows == row_count, (
                    f"Orphaned draft rows survived stop: total={total_rows}, final={row_count}"
                )
                assert row_count >= 2, f"Expected >=2 finalized mock cues, got {row_count}"

                # Test quick pace chip cycling right in live feed toolbar (实时 -> 标准 -> 慢读 -> 实时)
                expect(page.get_by_test_id("quick-pace-btn")).to_contain_text("实时")
                page.get_by_test_id("quick-pace-btn").click()
                expect(page.get_by_test_id("quick-pace-btn")).to_contain_text("标准")
                page.get_by_test_id("quick-pace-btn").click()
                expect(page.get_by_test_id("quick-pace-btn")).to_contain_text("慢读")
                page.get_by_test_id("quick-pace-btn").click()
                expect(page.get_by_test_id("quick-pace-btn")).to_contain_text("实时")

                # Star last cue & verify star filter
                target_row = final_rows.nth(row_count - 1)
                target_row.hover()
                target_row.get_by_test_id("cue-star-btn").click()
                expect(target_row).to_have_class(re.compile(r"\bis-starred\b"))
                expect(page.get_by_test_id("feed-star-filter")).to_contain_text("1")

                page.get_by_test_id("feed-star-filter").click()
                expect(page.locator(".sub-item:not(.hidden)")).to_have_count(1)
                page.get_by_test_id("feed-star-filter").click()
                expect(page.locator(".sub-item:not(.hidden)")).to_have_count(total_rows)

                # Search filter + clear
                first_zh_sample = final_rows.nth(0).locator(".sub-zh").inner_text().strip()[:4]
                page.get_by_test_id("feed-search-input").fill(first_zh_sample)
                assert page.locator(".sub-item:not(.hidden)").count() >= 1
                page.get_by_test_id("feed-search-input").fill("___NOMATCH_XYZ___")
                expect(page.locator("#feed-filter-empty")).to_be_visible()
                page.locator("#feed-search-clear").click()
                expect(page.locator("#feed-filter-empty")).to_be_hidden()

                # Double-click inline edit on second-to-last cue
                edit_row = final_rows.nth(row_count - 2)
                edit_row.locator(".sub-zh").dblclick()
                edit_input = page.get_by_test_id("cue-edit-input")
                expect(edit_input).to_be_visible()
                original_text = edit_input.input_value()
                edit_input.fill(f"{original_text}（已校对）")
                edit_input.press("Enter")
                expect(edit_row.locator(".sub-zh")).to_contain_text("已校对")

                # Export SRT + Markdown + ClipAtlas HTML -> verify ZERO secret leaks
                page.get_by_test_id("export-srt-btn").click()
                expect(page.get_by_test_id("live-export-banner")).to_be_visible(timeout=10000)
                page.get_by_test_id("export-md-btn").click()
                page.wait_for_timeout(200)
                page.get_by_test_id("export-atlas-btn").click()
                expect(page.get_by_test_id("live-export-banner")).to_contain_text(
                    "交互目录书", timeout=15000
                )

                out_dir = tmp_path / "output"
                srt_files = list(out_dir.glob("*.srt"))
                md_files = list(out_dir.glob("*.md"))
                html_files = list(out_dir.glob("*.html"))
                assert srt_files and md_files and html_files
                for exported in (srt_files[0], md_files[0], html_files[0]):
                    text = exported.read_text(encoding="utf-8")
                    assert TEST_SECRET_KEY not in text, f"Secret leaked in {exported.name}!"
                assert 'id="atlas-data"' in html_files[0].read_text(encoding="utf-8")

                # Verify Snackbar never collides with footer
                sb = page.locator("#snackbar")
                footer_box = page.get_by_test_id("live-footer").bounding_box()
                if sb.is_visible() and footer_box:
                    sb_box = sb.bounding_box()
                    if sb_box:
                        assert (
                            sb_box["y"] + sb_box["height"] <= footer_box["y"]
                            or sb_box["y"] >= footer_box["y"] + footer_box["height"]
                        ), f"Snackbar collides with stream footer! sb={sb_box}, footer={footer_box}"

                # Pulse equalizer + Screenshot 1: Light Main Workspace
                server.ctx.broadcaster.publish(
                    {
                        "type": "meter",
                        "rms": 0.14,
                        "peak": 0.44,
                        "speaking": True,
                        "silent_seconds": 0.0,
                    }
                )
                page.wait_for_timeout(150)
                _save_screenshot(page, "01_live_light_main.png", screenshot_dir, mirror_dir)

                # Screenshot 2: Google Dark Mode Main Workspace
                page.get_by_test_id("theme-toggle").click()
                expect(page.locator("html")).to_have_attribute("data-theme", "dark")
                page.wait_for_timeout(250)
                _save_screenshot(page, "02_live_dark_mode.png", screenshot_dir, mirror_dir)

                # --- Settings Drawer: Reading Pace, Steady Mode, Lightweight Runtime Card, Glossary & Hotkeys ---
                page.get_by_test_id("settings-open").click()
                expect(page.get_by_test_id("settings-drawer")).to_have_class(
                    re.compile(r"\bis-open\b")
                )
                expect(page.get_by_test_id("pace-pills")).to_be_visible()
                expect(page.get_by_test_id("set-subtitle-mode")).to_be_visible()
                expect(page.get_by_test_id("runtime-card")).to_be_visible()
                expect(page.get_by_test_id("runtime-rss-val")).to_contain_text("MB")
                expect(page.get_by_test_id("release-memory-btn")).to_be_visible()
                expect(page.get_by_test_id("install-cuda-btn")).to_be_visible()
                expect(page.get_by_test_id("set-idle-unload")).to_be_visible()

                # Test 1-click Release Model Memory button inside Settings Drawer -> verify truthful RSS (>= 10 MB!)
                page.get_by_test_id("release-memory-btn").click()
                page.wait_for_timeout(250)
                rss_label = page.get_by_test_id("runtime-rss-val").inner_text().strip()
                rss_match = re.search(r"(\d+)\s*MB", rss_label)
                assert rss_match and int(rss_match.group(1)) >= 10, (
                    f"Runtime card displayed fake/untruthful RSS after release: {rss_label!r}"
                )

                # Configure Reading Pace (慢读), Steady Mode (稳态防闪), 2行, Idle Auto-Unload (5分钟)
                page.get_by_test_id("pace-relaxed").click()
                page.get_by_test_id("mode-steady").click()
                page.locator('#set-overlay-lines button[data-lines="2"]').click()
                page.get_by_test_id("set-idle-unload").select_option("300")

                # Screenshot 3: Settings Drawer top (Reading pace, steady mode, 1/2/3 lines, RAM/GPU runtime card)
                page.locator(".drawer-body").evaluate("el => { el.scrollTop = 0; }")
                page.wait_for_timeout(200)
                _save_screenshot(
                    page, "03_settings_drawer_lightweight.png", screenshot_dir, mirror_dir
                )

                # Test DeepSeek preset auto-fill -> revert to free, set Whisper small.en, Glossary & font size
                page.get_by_test_id("preset-deepseek").click()
                expect(page.locator("#set-api-base")).to_have_value("https://api.deepseek.com/v1")
                expect(page.locator("#set-api-model")).to_have_value("deepseek-chat")
                page.get_by_test_id("preset-free").click()

                page.locator("#set-asr-model").select_option("small.en")
                page.get_by_test_id("set-glossary").fill(
                    "token=词元\nembedding=词嵌入\nattention=注意力机制"
                )
                page.locator("#set-overlay-size").fill("24")
                page.locator("#set-overlay-size").dispatch_event("input")

                # Verify Global Hotkeys card includes Alt+Shift+↑ / ↓
                expect(page.get_by_test_id("hotkeys-card")).to_contain_text("↑ / ↓")

                # Screenshot 4: Settings Drawer bottom (Glossary, Overlay Appearance, Global Hotkeys incl. Alt+Shift+↑/↓)
                page.locator(".drawer-body").evaluate("el => { el.scrollTop = el.scrollHeight; }")
                page.wait_for_timeout(200)
                _save_screenshot(
                    page, "04_settings_drawer_glossary_hotkeys.png", screenshot_dir, mirror_dir
                )

                # Save settings and verify persistence + cross-window sync to overlay!
                page.get_by_test_id("settings-save-btn").click()
                page.wait_for_timeout(300)

                _, saved_settings = _http_json(f"{base}/api/settings")
                assert saved_settings["asr_model"] == "small.en"
                assert saved_settings["reading_pace"] == "relaxed"
                assert saved_settings["subtitle_mode"] == "steady"
                assert saved_settings["overlay_lines"] == 2
                assert saved_settings["idle_unload_s"] == 300
                assert saved_settings["overlay_font_size"] == 24
                assert "token=词元" in saved_settings["glossary"]
                assert saved_settings["api_key_set"] is True
                expect(overlay_page.get_by_test_id("overlay-zh")).to_have_css("font-size", "24px")
                expect(overlay_page.get_by_test_id("ov-pace-btn")).to_contain_text("慢读")
                expect(overlay_page.get_by_test_id("ov-lines-btn")).to_have_text("2行")

                # --- Tab 2: Atlas Builder (Drag-and-Drop + Stepper + Build + Preview Modal) ---
                page.get_by_test_id("theme-toggle").click()
                expect(page.locator("html")).to_have_attribute("data-theme", "light")
                page.get_by_test_id("tab-atlas").click()
                expect(page.get_by_test_id("panel-atlas")).to_be_visible()
                expect(page.get_by_test_id("atlas-steps")).to_be_visible()
                expect(page.get_by_test_id("atlas-dropzone")).to_be_visible()

                page.evaluate(
                    "p => window.dispatchEvent(new CustomEvent('clipatlas-file-drop', { detail: { paths: [p] } }))",
                    str(vtt_file),
                )
                expect(page.get_by_test_id("atlas-input")).to_have_value(str(vtt_file))
                page.locator("#atlas-title-input").fill("LLM 快速入门交互目录书")
                page.get_by_test_id("atlas-build-btn").click()
                expect(page.get_by_test_id("atlas-result-card")).to_be_visible(timeout=20000)
                page.wait_for_timeout(200)
                _save_screenshot(page, "05_atlas_tab_result.png", screenshot_dir, mirror_dir)

                # Verify in-app preview modal loads generated HTML book cleanly (0 secret leaks)
                page.locator("#atlas-preview-btn").click()
                expect(page.locator("#preview-modal")).to_be_visible()
                preview_src = page.locator("#preview-iframe").get_attribute("src")
                assert preview_src and preview_src.startswith("/api/atlas/preview/")
                with urllib.request.urlopen(f"{base}{preview_src}", timeout=10.0) as resp:
                    assert resp.status == 200
                    preview_html = resp.read().decode("utf-8")
                    assert TEST_SECRET_KEY not in preview_html
                    assert 'id="atlas-data"' in preview_html

                assert not console_errors, f"Console errors detected: {console_errors}"
                assert not page_errors, f"Page errors detected: {page_errors}"
                assert not external_requests, (
                    f"Unexpected external network calls: {external_requests}"
                )
            finally:
                context.close()
                browser.close()
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 4. Real Non-Mock 3B1B Speech Readability QA (Sentence Completeness, Steady Mode,
#    reading_ms, ASR Latency, Audited HTML & RAM Release)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not DEMO_VIDEO_PATH.is_file(), reason="Real 3B1B demo video not present on disk"
)
def test_real_non_mock_3b1b_live_speech_to_chinese_atlas(tmp_path: Path) -> None:
    """Real non-mock end-to-end verification on 3b1b_llm_briefly.mp4:
    Actual English speech -> faster-whisper -> SentenceAggregator -> steady-mode EN->ZH -> clip-atlas HTML.
    """
    server = _start_isolated_server(tmp_path)
    base = server.base_url
    try:
        code, rt_before = _http_json(f"{base}/api/runtime/status")
        assert code == 200
        rss_before_mb = float(rt_before["memory_rss_mb"])

        code, _ = _http_json(
            f"{base}/api/settings",
            method="POST",
            payload={
                "asr_model": "base.en",
                "device_mode": "auto",
                "translator_mode": "free",
                "subtitle_mode": "steady",
                "glossary": "token=词元\nembedding=词嵌入\nattention=注意力机制",
            },
        )
        assert code == 200

        # Subscribe to live SSE events on background thread to audit steady-mode anti-flicker guarantee
        sse_events: list[dict[str, Any]] = []
        stop_sse = threading.Event()

        def _collect_sse() -> None:
            q = server.ctx.broadcaster.subscribe()
            try:
                while not stop_sse.is_set():
                    try:
                        ev = q.get(timeout=0.2)
                    except Exception:
                        continue
                    if ev is not None:
                        sse_events.append(ev)
            finally:
                server.ctx.broadcaster.unsubscribe(q)

        collector = threading.Thread(target=_collect_sse, daemon=True)
        collector.start()

        t0 = time.perf_counter()
        code, started = _http_json(
            f"{base}/api/live/start",
            method="POST",
            payload={
                "source_mode": "demo_file",
                "media_path": str(DEMO_VIDEO_PATH),
                "pacing": "fast",
                "max_duration_s": 25.0,
            },
        )
        assert code == 200 and started["running"] is True

        deadline = time.monotonic() + 90.0
        hist: dict[str, Any] = {}
        while time.monotonic() < deadline:
            _, hist = _http_json(f"{base}/api/live/history")
            segs = hist.get("segments") or []
            if not hist.get("running") and segs and all(not s.get("translating") for s in segs):
                break
            time.sleep(0.4)

        total_elapsed_s = time.perf_counter() - t0
        _http_json(f"{base}/api/live/stop", method="POST", payload={})
        stop_sse.set()
        collector.join(timeout=2.0)

        segs = [s for s in (hist.get("segments") or []) if s.get("is_final")]
        # Cohesive sentences: v0.2.0 chopped 22s into 7 fragments; v0.3.0 produces 3-5 complete sentences!
        assert 3 <= len(segs) <= 6, (
            f"Expected 3..6 cohesive sentences from 25s 3B1B speech, got {len(segs)}: {segs}"
        )

        combined_en = " ".join(str(s.get("en") or "") for s in segs).lower()
        expected_hits = [
            w for w in ("script", "movie", "assistant", "ai", "word", "text") if w in combined_en
        ]
        assert len(expected_hits) >= 4, (
            f"Recognized English did not match 3B1B speech: {combined_en}"
        )

        # Verify ZERO chopped dangling Chinese fragments like v0.2.0's "描述了之间的场景"
        combined_zh = " ".join(str(s.get("zh") or "") for s in segs)
        assert "描述了之间的场景" not in combined_zh, (
            f"Found chopped v0.2.0 dangling clause in ZH: {combined_zh}"
        )
        cjk_chars = re.findall(r"[\u4e00-\u9fff]", combined_zh)
        assert len(cjk_chars) >= 35, f"Expected rich Chinese translations, got: {combined_zh}"

        # Every finalized cue must carry human reading_ms in [2400, 6200]
        for seg in segs:
            rms = int(seg.get("reading_ms") or 0)
            assert 2400 <= rms <= 6200, f"Invalid reading_ms={rms} on segment {seg}"

        # Verify steady-mode anti-flicker: ZERO draft Chinese overwrites!
        draft_events = [
            e for e in sse_events if e.get("type") == "subtitle" and e.get("is_final") is False
        ]
        draft_zh_flickers = [e for e in draft_events if (e.get("zh") or "").strip()]
        assert not draft_zh_flickers, (
            f"Steady mode leaked draft Chinese flickers: {draft_zh_flickers}"
        )

        # Export live real session to interactive clip-atlas HTML and audit_html()
        code, exp = _http_json(
            f"{base}/api/live/export-atlas",
            method="POST",
            payload={"title": "3Blue1Brown Real Live QA Book v0.3.0"},
        )
        assert code == 200 and exp["ok"] is True
        html_path = Path(exp["html_path"])
        assert html_path.is_file()
        audited_doc = audit_html(html_path.read_text(encoding="utf-8"))
        assert audited_doc.is_bilingual is True
        assert len(audited_doc.cues) >= 3

        # Verify manual model unload / release-memory frees loaded ASR model honestly (>= 10 MB, < loaded RSS)
        code, rt_loaded = _http_json(f"{base}/api/runtime/status")
        assert code == 200
        rss_loaded_mb = float(rt_loaded["memory_rss_mb"])
        code, rel = _http_json(f"{base}/api/runtime/release-memory", method="POST", payload={})
        assert code == 200 and rel["ok"] is True
        assert rel["asr_model_loaded"] is False
        rss_after_mb = float(rel["memory_rss_mb"])
        assert rss_after_mb >= 10.0, f"Untruthful fake RSS after release-memory: {rss_after_mb} MB"
        assert rss_after_mb <= rss_loaded_mb, (
            f"Expected RSS not to grow after unload: {rss_loaded_mb} -> {rss_after_mb}"
        )

        asr_ms_list = [int(s["asr_ms"]) for s in segs if int(s.get("asr_ms") or 0) > 0]
        tr_ms_list = [int(s["translate_ms"]) for s in segs if int(s.get("translate_ms") or 0) > 0]
        avg_asr = sum(asr_ms_list) / len(asr_ms_list) if asr_ms_list else 0.0
        avg_tr = sum(tr_ms_list) / len(tr_ms_list) if tr_ms_list else 0.0
        print(
            f"\n[REAL 3B1B v0.3.0 QA] device={hist.get('active_device')} ({hist.get('active_device_label')}) "
            f"| cues={len(segs)} (vs v0.2.0: 7 choppy) | drafts={len(draft_events)} (zh_flickers=0) "
            f"| avg_asr_ms={avg_asr:.1f}ms (min={min(asr_ms_list, default=0)}ms, max={max(asr_ms_list, default=0)}ms) "
            f"| avg_translate_ms={avg_tr:.1f}ms | RAM={rss_before_mb:.1f}->{rss_loaded_mb:.1f}->{rss_after_mb:.1f}MB "
            f"| wall={total_elapsed_s:.2f}s | html={html_path.stat().st_size:,} bytes"
        )
        for s in segs:
            print(
                f"  [{s['id']}] (asr={s.get('asr_ms')}ms tr={s.get('translate_ms')}ms "
                f"read={s.get('reading_ms')}ms merged={s.get('merged')}) "
                f"EN: {s['en']} -> ZH: {s['zh']}"
            )
    finally:
        server.shutdown()


# ---------------------------------------------------------------------------
# 5. v2 Translation 100x UI E2E (12 Presets, Style Pills, Connection Test,
#    Detect-Local, Local-MT Idle SSE Guard, Fluency Toggles & Batch Retranslate)
# ---------------------------------------------------------------------------


def test_v2_translation_ui_controls_presets_local_ai_and_retranslate(tmp_path: Path) -> None:
    from backend.translator import SubtitleTranslator, TranslatorConfig

    def _stub_http(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if req.full_url.endswith("/chat/completions"):
            return 200, json.dumps(
                {"choices": [{"message": {"content": "地道口语精修字幕"}}]}
            ).encode("utf-8")
        payload = [[["免配置测试成功译文", "x"]], None, "en"]
        return 200, json.dumps(payload).encode("utf-8")

    stub_tr = SubtitleTranslator(TranslatorConfig(mode="free"), http_opener=_stub_http)
    server = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=PROJECT_ROOT / "ui",
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "output",
        translator=stub_tr,
    )
    server.start_in_thread()
    base = server.base_url

    console_errors: list[str] = []
    page_errors: list[str] = []
    external_requests: list[str] = []

    try:
        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            context = browser.new_context(viewport={"width": 1180, "height": 820})
            try:
                page = context.new_page()
                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "request",
                    lambda req: (
                        external_requests.append(req.url)
                        if req.url.startswith(("http://", "https://"))
                        and not req.url.startswith(base)
                        else None
                    ),
                )

                page.goto(f"{base}/", wait_until="networkidle")

                # 1) Top-bar Style quick selector persists to backend
                expect(page.get_by_test_id("style-select")).to_be_visible()
                page.get_by_test_id("style-select").select_option("tech_podcast")
                page.wait_for_timeout(200)
                _, cfg_after_style = _http_json(f"{base}/api/settings")
                assert cfg_after_style["translation_style"] == "tech_podcast"

                # 2) Open Settings Drawer -> verify all 12 contract presets & smart API-key visibility
                page.get_by_test_id("settings-open").click()
                expect(page.get_by_test_id("settings-drawer")).to_have_class(
                    re.compile(r"\bis-open\b")
                )

                for pid in (
                    "free",
                    "deepseek",
                    "siliconflow",
                    "qwen_mt",
                    "qwen",
                    "gemini",
                    "groq",
                    "openrouter",
                    "openai",
                    "ollama",
                    "local_mt",
                    "custom",
                ):
                    expect(page.get_by_test_id(f"preset-{pid}")).to_be_visible()

                # Cloud preset shows API key field & hides no-key banner
                page.get_by_test_id("preset-siliconflow").click()
                expect(page.locator("#set-api-base")).to_have_value("https://api.siliconflow.cn/v1")
                expect(page.locator("#set-api-model")).to_have_value("tencent/Hunyuan-MT-7B")
                expect(page.get_by_test_id("api-key-field")).to_be_visible()
                expect(page.get_by_test_id("no-key-banner")).to_be_hidden()

                # Local MT preset hides API key field & shows no-key banner
                page.get_by_test_id("preset-local_mt").click()
                expect(page.locator("#set-api-base")).to_have_value("http://127.0.0.1:18181/v1")
                expect(page.locator("#set-api-model")).to_have_value("HY-MT1.5-1.8B")
                expect(page.get_by_test_id("api-key-field")).to_be_hidden()
                expect(page.get_by_test_id("no-key-banner")).to_be_visible()

                # Free preset + live Connection Test button
                page.get_by_test_id("preset-free").click()
                expect(page.get_by_test_id("api-key-field")).to_be_hidden()
                page.get_by_test_id("test-translator-btn").click()
                expect(page.get_by_test_id("translator-test-result")).to_be_visible(timeout=5000)
                expect(page.get_by_test_id("translator-test-result")).to_contain_text(
                    "免配置测试成功译文"
                )

                # 3) Local AI Discovery button & SSE local_mt stage="idle" guard
                page.get_by_test_id("detect-local-btn").click()
                expect(page.get_by_test_id("local-servers-list")).to_be_visible(timeout=5000)

                server.ctx.broadcaster.publish(
                    {
                        "type": "runtime_progress",
                        "task": "local_mt",
                        "target": "local_mt",
                        "stage": "idle",
                        "percent": 0,
                        "progress": 0.0,
                        "message": "已停止本地 HY-MT1.5 引擎并释放显存",
                        "installed": False,
                        "running": False,
                        "status": {"installed": False, "running": False, "downloading": False},
                    }
                )
                page.wait_for_timeout(200)
                badge_now = page.get_by_test_id("local-mt-status-badge").inner_text().strip()
                assert badge_now != "部署中", (
                    f"SSE stage=idle falsely set deploying state: {badge_now!r}"
                )
                assert page.get_by_test_id("local-mt-progress-wrap").is_hidden()

                # 4) Fluency style pills, context window & 4 toggles persist on Save
                page.get_by_test_id("style-concise").click()
                page.get_by_test_id("set-context-window").select_option("8")
                page.get_by_test_id("set-two-pass-refine").uncheck()
                page.get_by_test_id("set-subtitle-punctuation").uncheck()
                page.get_by_test_id("set-asr-filler-cleanup").uncheck()
                page.get_by_test_id("set-fallback-to-free").uncheck()
                page.get_by_test_id("settings-save-btn").click()
                page.wait_for_timeout(250)

                _, saved_cfg = _http_json(f"{base}/api/settings")
                assert saved_cfg["translation_style"] == "concise"
                assert saved_cfg["translation_context_window"] == 8
                assert saved_cfg["two_pass_refine"] is False
                assert saved_cfg["subtitle_punctuation"] == "standard"
                assert saved_cfg["asr_filler_cleanup"] is False
                assert saved_cfg["fallback_to_free"] is False

                # 5) Batch "润色全部字幕" button + refined badge + overlay in-place 0px overlap
                _http_json(
                    f"{base}/api/settings",
                    method="POST",
                    payload={
                        "translator_mode": "openai",
                        "api_base": "https://api.deepseek.com/v1",
                        "api_key": TEST_SECRET_KEY,
                        "api_model": "deepseek-chat",
                        "subtitle_punctuation": "clean",
                    },
                )
                overlay_page = context.new_page()
                overlay_page.set_viewport_size({"width": 900, "height": 226})
                overlay_page.goto(f"{base}/overlay", wait_until="networkidle")
                overlay_page.mouse.move(2, 2)
                _wait_overlay_sse_ready(overlay_page, server)

                _http_json(
                    f"{base}/api/live/start",
                    method="POST",
                    payload={"source_mode": "mock", "mock_interval_ms": 60},
                )
                expect(page.locator(".sub-item:not(.is-draft)")).to_have_count(4, timeout=8000)
                page.wait_for_timeout(300)

                # Click "润色全部字幕" -> triggers POST /api/live/retranslate -> SSE subtitle_update
                expect(page.get_by_test_id("retranslate-all-btn")).to_be_visible()
                page.get_by_test_id("retranslate-all-btn").click()
                expect(page.get_by_test_id("cue-refined-tag")).to_have_count(4, timeout=8000)
                expect(page.locator(".sub-item .sub-zh").first).to_contain_text("地道口语精修字幕")

                # Overlay updated in-place cleanly without duplicating cues or breaking 0px overlap
                expect(overlay_page.get_by_test_id("overlay-zh")).to_have_text(
                    "地道口语精修字幕", timeout=4000
                )
                _assert_overlay_strict_zero_overlap(
                    overlay_page, context_label="v2-after-retranslate-refined"
                )

                assert not console_errors, f"Console errors: {console_errors}"
                assert not page_errors, f"Page errors: {page_errors}"
                assert not external_requests, f"External requests: {external_requests}"
            finally:
                context.close()
                browser.close()
    finally:
        server.shutdown()
