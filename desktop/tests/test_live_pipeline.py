"""Comprehensive offline unit & integration tests for ClipAtlas Studio backend v0.3.0."""

from __future__ import annotations

import http.client
import json
import math
import sys
import threading
import time
import types
import urllib.error
import urllib.request
import wave
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from clip_atlas.render import audit_html

import backend as backend_pkg
from backend import (
    CUDA_PENDING_REMOVE_MARKER,
    asr_engine,
    audio_capture,
    cleanup_deferred_cuda_runtime,
    ensure_faster_whisper_av_guard,
    get_process_memory_rss_mb,
    is_av_available,
)
from backend import server as server_mod
from backend.asr_engine import (
    HF_MIRROR_ENDPOINT,
    FasterWhisperASR,
    GPUInfo,
    filter_whisper_hallucination,
    list_available_models,
)
from backend.atlas_bridge import write_bilingual_vtt
from backend.audio_capture import (
    TARGET_SAMPLE_RATE,
    AdaptiveVADChunker,
    AudioMeterFrame,
    MediaFileAudioSource,
    _StatefulResampler,
    pcm_to_mono_16k_float32,
)
from backend.live_pipeline import (
    LivePipelineController,
    LiveSegment,
    LocalAgreementTracker,
    SentenceAggregator,
    SettingsStore,
    SSEBroadcaster,
    compute_reading_ms,
    dedupe_boundary_overlap,
    is_dangling_clause,
    mask_api_key,
    split_into_sentence_units,
    stitch_english_clauses,
)
from backend.server import ClipAtlasStudioServer, create_server
from backend.translator import (
    SubtitleTranslator,
    TranslatorConfig,
    apply_glossary_postprocess,
    normalize_zh_subtitle,
    parse_glossary,
)


def _sine_wave(
    freq_hz: float, duration_s: float, sample_rate: int = 16000, amp: float = 0.25
) -> np.ndarray:
    t = np.arange(int(sample_rate * duration_s), dtype=np.float32) / float(sample_rate)
    return (amp * np.sin(2.0 * math.pi * freq_hz * t)).astype(np.float32)


def _write_test_wav(path: Path, samples_16k: np.ndarray, sample_rate: int = 16000) -> Path:
    clipped = np.clip(samples_16k, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return path


def _http_json(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.headers), json.loads(raw)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, dict(err.headers), json.loads(raw)


# ---------------------------------------------------------------------------
# 1. PCM Resampling, Stateful 48kHz Decimation, VAD Chunker & Meter Telemetry
# ---------------------------------------------------------------------------


def test_pcm_to_mono_16k_resampling_48k_stereo_int16_and_44k_float32() -> None:
    sr = 48000
    mono_src = _sine_wave(440.0, 1.0, sample_rate=sr, amp=0.5)
    stereo = np.column_stack([mono_src, mono_src]).reshape(-1)
    raw_int16 = (stereo * 32767.0).astype(np.int16).tobytes()

    out = pcm_to_mono_16k_float32(raw_int16, sr, channels=2, sample_width=2, is_float=False)
    assert out.dtype == np.float32
    assert abs(out.size - TARGET_SAMPLE_RATE) <= 2
    assert float(np.max(np.abs(out))) <= 1.0

    freqs = np.fft.rfftfreq(out.size, d=1.0 / TARGET_SAMPLE_RATE)
    mag = np.abs(np.fft.rfft(out))
    peak_freq = float(freqs[int(np.argmax(mag))])
    assert abs(peak_freq - 440.0) < 5.0

    # Stateful 48kHz -> 16kHz streaming resampler across 80ms chunks preserves 440Hz cleanly
    resampler = _StatefulResampler(48000, 2)
    chunk_bytes = (48000 // 10) * 2 * 2  # 100ms stereo int16
    chunks = [
        resampler.push(raw_int16[i : i + chunk_bytes], sample_width=2, is_float=False)
        for i in range(0, len(raw_int16), chunk_bytes)
    ]
    streamed = np.concatenate(chunks)
    assert abs(streamed.size - TARGET_SAMPLE_RATE) <= 10
    s_freqs = np.fft.rfftfreq(streamed.size, d=1.0 / TARGET_SAMPLE_RATE)
    s_peak = float(s_freqs[int(np.argmax(np.abs(np.fft.rfft(streamed))))])
    assert abs(s_peak - 440.0) < 5.0

    # 44.1 kHz stereo float32 (0.5 s) -> ~8000 samples
    sr44 = 44100
    mono44 = _sine_wave(300.0, 0.5, sample_rate=sr44, amp=0.4)
    stereo44 = np.column_stack([mono44, mono44 * 0.5]).astype(np.float32).tobytes()
    out44 = pcm_to_mono_16k_float32(stereo44, sr44, channels=2, sample_width=4, is_float=True)
    assert abs(out44.size - 8000) <= 5
    assert float(np.max(np.abs(out44))) > 0.2

    assert pcm_to_mono_16k_float32(b"", 48000, 2).size == 0


def test_adaptive_vad_chunker_pause_interim_overlap_meter_and_flush() -> None:
    meters: list[AudioMeterFrame] = []
    vad = AdaptiveVADChunker(
        min_speech_s=1.0,
        max_chunk_s=3.0,
        silence_s=0.4,
        overlap_s=0.3,
        preroll_s=0.3,
        interim_interval_s=1.0,
        on_meter=meters.append,
        meter_interval_s=0.1,
    )

    # 1.0s silence -> no segments, but meter tracks silent_seconds climbing to ~1.0s
    silence_1s = np.zeros(TARGET_SAMPLE_RATE, dtype=np.float32)
    assert vad.feed(silence_1s) == []
    assert len(meters) >= 8
    assert meters[-1].speaking is False
    assert meters[-1].silent_seconds >= 0.9
    evt = meters[-1].to_event()
    assert evt["type"] == "meter"
    assert "rms" in evt and "peak" in evt and "db" in evt and "silent_seconds" in evt

    # 1.6s speech + 0.6s pause -> emits interim + final segment with pre-roll & resets silence
    speech = _sine_wave(320.0, 1.6, amp=0.2)
    pause = np.zeros(int(TARGET_SAMPLE_RATE * 0.6), dtype=np.float32)
    segs = vad.feed(np.concatenate([speech, pause]))
    finals = [s for s in segs if s.is_final]
    interims = [s for s in segs if not s.is_final]
    assert len(interims) >= 1
    assert len(finals) == 1
    assert finals[0].end_ms > finals[0].start_ms
    assert finals[0].start_ms <= 800
    assert any(m.speaking and m.silent_seconds == 0.0 and m.rms > 0.05 for m in meters)

    # Continuous 4.0s speech forces a split at max_chunk_s=3.0s with 0.3s overlap
    vad.reset()
    long_speech = _sine_wave(280.0, 4.0, amp=0.25)
    segs_long = vad.feed(long_speech)
    forced_finals = [s for s in segs_long if s.is_final]
    assert len(forced_finals) == 1
    assert 2800 <= forced_finals[0].end_ms <= 3200
    assert forced_finals[0].forced_split is True

    flushed = vad.flush()
    assert flushed is not None
    assert flushed.is_final is True
    assert flushed.start_ms < forced_finals[0].end_ms
    assert vad.flush() is None


# ---------------------------------------------------------------------------
# 2. LocalAgreement-2, Clause Flushing, Overlap Dedup & Hallucination Filter
# ---------------------------------------------------------------------------


def test_local_agreement_clause_flush_overlap_dedup_and_hallucinations() -> None:
    tracker = LocalAgreementTracker()

    # Pass 1 -> unconfirmed yet
    u1 = tracker.update("Imagine you happen across a short movie")
    assert u1.changed is True
    assert u1.confirmed_prefix == ""
    assert u1.flush_clause is None

    # Pass 2 -> common prefix confirmed ("Imagine you happen across a short movie")
    u2 = tracker.update("Imagine you happen across a short movie script. The script has what")
    assert u2.confirmed_prefix.startswith("Imagine you happen across a short movie")

    # Pass 3 -> full first sentence confirmed with trailing words -> clause flush!
    u3 = tracker.update(
        "Imagine you happen across a short movie script. The script has what the person asks"
    )
    assert u3.flush_clause == "Imagine you happen across a short movie script."
    assert u3.remaining_tail.startswith("The script has what")

    # Finalize returns only the remaining tail, never duplicating flushed sentence
    tail = tracker.finalize(
        "Imagine you happen across a short movie script. The script has what the person asks."
    )
    assert tail == "The script has what the person asks."

    # Boundary word-overlap deduplication across forced VAD splits
    deduped = dedupe_boundary_overlap(
        "Large language models predict what token",
        "predict what token is most likely to come next.",
    )
    assert deduped == "is most likely to come next."

    # Strong Whisper hallucination filter
    assert filter_whisper_hallucination("Thanks for watching!", rms=0.2) == ""
    assert filter_whisper_hallucination("Subtitles by Amara.org", rms=0.2) == ""
    assert filter_whisper_hallucination("the the the the the", rms=0.2) == ""
    assert filter_whisper_hallucination("you know, you know, you know, you know", rms=0.2) == ""
    assert filter_whisper_hallucination("You", rms=0.01) == ""
    assert (
        filter_whisper_hallucination("Attention lets tokens share context.", rms=0.15)
        == "Attention lets tokens share context."
    )


# ---------------------------------------------------------------------------
# 3. Faster-Whisper ASR CUDA -> CPU Fallback, Hallucination Guard & HF Mirror
# ---------------------------------------------------------------------------


@dataclass
class _FakeWhisperSeg:
    text: str
    no_speech_prob: float = 0.05
    avg_logprob: float = -0.2
    compression_ratio: float = 1.2


def test_asr_cuda_fallback_to_cpu_int8_and_hallucination_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        asr_engine,
        "detect_gpu_info",
        lambda force_refresh=False: GPUInfo(
            gpu_available=True,
            gpu_name="NVIDIA GeForce RTX 5060 Laptop GPU",
            cuda_device_count=1,
            cublas_available=True,
            vram_mb=8151,
        ),
    )

    calls: list[tuple[str, str]] = []

    class _FakeModel:
        def __init__(self, device: str, fail_on_cuda: bool = True) -> None:
            self.device = device
            self.fail_on_cuda = fail_on_cuda

        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            if self.device == "cuda" and self.fail_on_cuda:
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
            if audio.size <= 3200:
                return [], {}
            return [
                _FakeWhisperSeg("Hello transformers.", no_speech_prob=0.05, avg_logprob=-0.2),
                _FakeWhisperSeg("Hallucinated noise", no_speech_prob=0.92, avg_logprob=-0.1),
                _FakeWhisperSeg("Loop loop loop", compression_ratio=3.1),
            ], {}

    def _factory(model_name: str, **kwargs: Any) -> _FakeModel:
        calls.append((kwargs["device"], kwargs["compute_type"]))
        return _FakeModel(device=kwargs["device"], fail_on_cuda=True)

    statuses: list[str] = []
    asr = FasterWhisperASR(
        model_name="base.en",
        device_mode="auto",
        cache_dir=tmp_path / "models",
        model_factory=_factory,
    )
    res = asr.transcribe(_sine_wave(300.0, 1.0, amp=0.2), on_status=statuses.append)
    assert res.device == "cpu"
    assert res.text == "Hello transformers."
    assert calls == [("cuda", "float16"), ("cpu", "int8")]
    assert "CPU int8" in asr.fallback_reason
    assert any("CUDA" in s for s in statuses)
    assert any("CPU" in s for s in statuses)

    # Hallucination phrase on near-quiet chunk is filtered out
    class _ThankYouModel:
        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            if audio.size <= 3200:
                return [], {}
            return [_FakeWhisperSeg("Thank you.")], {}

    asr_quiet = FasterWhisperASR(
        model_name="tiny.en",
        device_mode="cpu",
        cache_dir=tmp_path / "models",
        model_factory=lambda *a, **kw: _ThankYouModel(),
    )
    quiet_res = asr_quiet.transcribe(_sine_wave(200.0, 1.0, amp=0.01))
    assert quiet_res.text == ""


def test_asr_hf_mirror_auto_fallback_and_models_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "models"
    # Verify model inventory lists all 5 recommended models
    models = list_available_models(cache_dir=cache_dir)
    ids = [m["id"] for m in models]
    for expected in ("tiny.en", "base.en", "small.en", "distil-medium.en", "large-v3-turbo"):
        assert expected in ids

    # Mock huggingface_hub.snapshot_download to fail on default HF, succeed on hf-mirror.com
    seen_endpoints: list[str | None] = []
    fake_snap = cache_dir / "models--Systran--faster-whisper-tiny.en" / "snapshots" / "abc123"

    def _fake_snapshot_download(**kwargs: Any) -> str:
        ep = kwargs.get("endpoint")
        seen_endpoints.append(ep)
        if ep is None:
            raise OSError("Connection timed out to huggingface.co")
        fake_snap.mkdir(parents=True, exist_ok=True)
        (fake_snap / "model.bin").write_bytes(b"fake-ct2-weights")
        return str(fake_snap)

    fake_hf_mod = types.ModuleType("huggingface_hub")
    fake_hf_mod.snapshot_download = _fake_snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf_mod)
    # Ensure we don't hit real user HF cache on disk for this synthetic model dir test
    monkeypatch.setattr(
        asr_engine, "_find_cached_model_snapshot", lambda name, cache_dir=None: None
    )

    stages: list[tuple[str, str]] = []
    asr = FasterWhisperASR(
        model_name="tiny.en", device_mode="cpu", hf_mirror="auto", cache_dir=cache_dir
    )
    local_dir = asr.download_model_files("tiny.en", on_stage=lambda s, m: stages.append((s, m)))
    assert local_dir == str(fake_snap)
    assert seen_endpoints == [None, HF_MIRROR_ENDPOINT]
    assert any(st == "downloading_model" and "hf-mirror.com" in msg for st, msg in stages)


# ---------------------------------------------------------------------------
# 4. Translator Modes, 3-Sentence Context, Glossary, Fast Draft, Failover & Circuit Breaker
# ---------------------------------------------------------------------------


def test_translator_modes_cache_context_glossary_fast_draft_and_failover() -> None:
    http_calls: list[tuple[str, dict[str, str], bytes | None]] = []

    def _mock_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        headers = {k.lower(): v for k, v in req.header_items()}
        http_calls.append((req.full_url, headers, req.data))
        if "translate.googleapis.com" in req.full_url:
            payload = [
                [["大语言模型预测下一个 token。", "Large language models predict the next token."]],
                None,
                "en",
            ]
            return 200, json.dumps(payload).encode("utf-8")
        if req.full_url.endswith("/chat/completions"):
            body = json.loads((req.data or b"{}").decode("utf-8"))
            last_user = body["messages"][-1]["content"]
            marker = "<current>"
            if marker in last_user and "</current>" in last_user:
                cur_en = last_user.split(marker, 1)[1].split("</current>", 1)[0]
            else:
                cur_en = last_user
            reply = f"「大模型上下文精译：{cur_en}」"
            return 200, json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")
        if req.full_url.endswith("/api/chat"):
            return 200, json.dumps({"message": {"content": "本地模型翻译成功。"}}).encode("utf-8")
        return 404, b"{}"

    # 1) Free mode + glossary post-processing + LRU cache
    glossary_str = "token=词元\nembedding=词嵌入\nattention=注意力机制"
    assert len(parse_glossary(glossary_str)) == 3
    assert (
        apply_glossary_postprocess("next token", "下一个 token。", parse_glossary(glossary_str))
        == "下一个 词元。"
    )

    translator = SubtitleTranslator(
        TranslatorConfig(mode="free", glossary=glossary_str), http_opener=_mock_opener
    )
    r1 = translator.translate("Large language models predict the next token.")
    assert "词元" in r1.zh
    assert r1.cached is False
    assert len(http_calls) == 1

    r2 = translator.translate("Large  language models   predict the next token.")
    assert r2.zh == r1.zh
    assert r2.cached is True
    assert len(http_calls) == 1

    # 2) OpenAI mode: fast draft uses free path without polluting LLM final cache;
    #    final uses Pro LLM with structured XML <glossary>/<context>/<current> prompt!
    secret_key = "sk-test-super-secret-987654321"
    translator.update_config(
        TranslatorConfig(
            mode="openai",
            api_base="https://api.example.com/v1",
            api_key=secret_key,
            api_model="deepseek-chat",
            glossary=glossary_str,
            fast_draft_for_llm=True,
            context_window=3,
        )
    )
    draft_res = translator.translate("Attention lets tokens share information.", is_final=False)
    assert draft_res.provider == "google_gtx"
    assert "translate.googleapis.com" in http_calls[-1][0]

    # Now final translation on the EXACT SAME sentence must hit OpenAI (NOT the draft cache!)
    r3 = translator.translate("Attention lets tokens share information.", is_final=True)
    assert r3.zh == "大模型上下文精译：注意力机制 lets 词元 share information."
    assert r3.provider == "openai"
    last_url, last_headers, last_data = http_calls[-1]
    assert last_url == "https://api.example.com/v1/chat/completions"
    assert last_headers["authorization"] == f"Bearer {secret_key}"
    sent_messages = json.loads((last_data or b"{}").decode("utf-8"))["messages"]
    assert len(sent_messages) == 2
    assert sent_messages[0]["role"] == "system"
    assert "token -> 词元" in sent_messages[0]["content"]
    assert "embedding -> 词嵌入" in sent_messages[0]["content"]
    assert "<glossary>" in sent_messages[1]["content"]
    assert "<context>" in sent_messages[1]["content"]
    assert (
        "<current>Attention lets tokens share information.</current>" in sent_messages[1]["content"]
    )

    # Add 3 more finals -> verify structured XML rolling window carries 3 prior turns (no fake chat-turn replay!)
    translator.translate("Sentence two about embeddings.", is_final=True)
    translator.translate("Sentence three about transformers.", is_final=True)
    translator.translate("Sentence four checks rolling window.", is_final=True)
    sent_four = json.loads((http_calls[-1][2] or b"{}").decode("utf-8"))["messages"]
    assert len(sent_four) == 2
    ctx_block = sent_four[1]["content"]
    assert "[1] EN:" in ctx_block and "[2] EN:" in ctx_block and "[3] EN:" in ctx_block
    assert "[4] EN:" not in ctx_block
    assert "<current>Sentence four checks rolling window.</current>" in ctx_block

    # 3) Ollama mode (default clean subtitle punctuation strips trailing "。", standard preserves it)
    translator.update_config(
        TranslatorConfig(
            mode="ollama", ollama_base="http://127.0.0.1:11434", ollama_model="qwen2.5:7b"
        )
    )
    r4 = translator.translate("Transformers scale smoothly.")
    assert r4.zh == "本地模型翻译成功"
    assert http_calls[-1][0] == "http://127.0.0.1:11434/api/chat"
    r4_std = translator.translate(
        "Transformers scale smoothly.",
        config_override=TranslatorConfig(
            mode="ollama",
            ollama_base="http://127.0.0.1:11434",
            ollama_model="qwen2.5:7b",
            subtitle_punctuation="standard",
        ),
        bypass_cache=True,
    )
    assert r4_std.zh == "本地模型翻译成功。"

    # 4) Passthrough mode (zero network)
    before = len(http_calls)
    translator.update_config(TranslatorConfig(mode="passthrough"))
    r5 = translator.translate("English only caption.")
    assert r5.zh == ""
    assert r5.mode == "passthrough"
    assert len(http_calls) == before

    # 5) Free failover to MyMemory + circuit breaker + secret redaction
    failover_urls: list[str] = []

    def _failover_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        failover_urls.append(req.full_url)
        if "mymemory.translated.net" in req.full_url:
            return 200, json.dumps({"responseData": {"translatedText": "备用线路翻译成功"}}).encode(
                "utf-8"
            )
        raise OSError("Google endpoint blocked")

    fb_t = SubtitleTranslator(TranslatorConfig(mode="free"), http_opener=_failover_opener)
    fb_res = fb_t.translate("Fallback test sentence one.")
    assert fb_res.zh == "备用线路翻译成功"
    assert fb_res.provider == "mymemory"
    # Second call fails Google again -> opens circuit breaker for Google endpoints
    fb_t.translate("Fallback test sentence two.")
    # Third call goes straight to MyMemory with 1 HTTP call (circuit breaker open!)
    before_cb = len(failover_urls)
    fb_res3 = fb_t.translate("Fallback test sentence three.")
    assert fb_res3.provider == "mymemory"
    assert len(failover_urls) - before_cb == 1

    # Secret redaction on error
    def _failing_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        raise RuntimeError(f"Upstream rejected token {secret_key}")

    bad_t = SubtitleTranslator(
        TranslatorConfig(mode="openai", api_key=secret_key), http_opener=_failing_opener
    )
    err_res = bad_t.translate("Will fail cleanly")
    assert err_res.zh == ""
    assert err_res.error is not None
    assert secret_key not in err_res.error


# ---------------------------------------------------------------------------
# 5. Non-Blocking Decoupled Async Translation Pipeline
# ---------------------------------------------------------------------------


def test_decoupled_nonblocking_translation_does_not_stall_asr(tmp_path: Path) -> None:
    store = SettingsStore(data_dir=tmp_path)
    broadcaster = SSEBroadcaster()
    sub_q = broadcaster.subscribe()

    asr_done_times: list[float] = []

    class _FastStubModel:
        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            if audio.size <= 3200:
                return [], {}
            asr_done_times.append(time.monotonic())
            return [_FakeWhisperSeg(f"Sentence number {len(asr_done_times)} spoken clearly.")], {}

    def _slow_translator_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        time.sleep(0.25)
        payload = [[["慢速网络译文。", "slow"]], None, "en"]
        return 200, json.dumps(payload).encode("utf-8")

    asr = FasterWhisperASR(
        model_name="tiny.en",
        device_mode="cpu",
        cache_dir=tmp_path / "models",
        model_factory=lambda *a, **kw: _FastStubModel(),
    )
    translator = SubtitleTranslator(
        TranslatorConfig(mode="free"), http_opener=_slow_translator_opener
    )
    ctrl = LivePipelineController(
        settings_store=store, broadcaster=broadcaster, asr_engine=asr, translator=translator
    )

    wav = np.concatenate(
        [
            _sine_wave(320.0, 1.0, amp=0.25),
            np.zeros(int(TARGET_SAMPLE_RATE * 0.6), dtype=np.float32),
            _sine_wave(360.0, 1.0, amp=0.25),
            np.zeros(int(TARGET_SAMPLE_RATE * 0.6), dtype=np.float32),
        ]
    )
    wav_path = _write_test_wav(tmp_path / "two_utterances.wav", wav)

    ctrl.start(source_mode="demo_file", media_path=str(wav_path), playback_rate=0.0)
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        hist = ctrl.get_history()
        if not hist["running"] and len(hist["segments"]) >= 2:
            break
        time.sleep(0.05)
    ctrl.close()

    # Both ASR passes completed within < 120ms of each other (NOT blocked by 250ms HTTP sleep!)
    assert len(asr_done_times) >= 2
    assert (asr_done_times[1] - asr_done_times[0]) < 0.20

    # Both final segments received their async ZH translation before EOF finished!
    hist = ctrl.get_history()
    assert len(hist["segments"]) >= 2
    assert all(
        seg["zh"] == "慢速网络译文" and seg["translating"] is False for seg in hist["segments"]
    )

    # SSE stream emitted initial English (translating=True) then updated same ID (translating=False)
    events: list[dict[str, Any]] = []
    while not sub_q.empty():
        ev = sub_q.get_nowait()
        if ev is not None:
            events.append(ev)
    sub_events = [e for e in events if e.get("type") == "subtitle" and e.get("is_final")]
    assert any(e.get("translating") is True for e in sub_events)
    assert any(e.get("translating") is False and e.get("zh") == "慢速网络译文" for e in sub_events)


# ---------------------------------------------------------------------------
# 6. Settings Store Persistence (Extended Fields) & Key Hygiene
# ---------------------------------------------------------------------------


def test_settings_store_persistence_and_api_key_protection(tmp_path: Path) -> None:
    store = SettingsStore(data_dir=tmp_path)
    defaults = store.get()
    assert defaults.chunk_seconds == 2.4
    assert defaults.overlay_lines == 2
    assert defaults.subtitle_mode == "fast"
    assert defaults.reading_pace == "brisk"
    assert defaults.min_hold_ms == 1800
    assert defaults.idle_unload_s == 120

    secret = "sk-live-secret-abcdef1234"
    updated = store.update(
        {
            "asr_model": "distil-medium.en",
            "device_mode": "cpu",
            "translator_mode": "openai",
            "api_key": secret,
            "chunk_seconds": 99.0,  # clamped to 6.5
            "overlay_font_size": 28,
            "overlay_opacity": 0.9,
            "show_english": False,
            "overlay_x": 320,
            "overlay_y": 880,
            "overlay_width": 1120,
            "overlay_locked": True,
            "overlay_lines": 3,
            "subtitle_mode": "fast",
            "reading_pace": "relaxed",
            "min_hold_ms": 4800,
            "idle_unload_s": 300,
            "glossary": [{"en": "token", "zh": "词元"}, {"en": "logit", "zh": "对数几率"}],
            "hf_mirror": True,
            "vad_aggressiveness": "fast",
        }
    )
    assert updated.asr_model == "distil-medium.en"
    assert updated.chunk_seconds == 6.5
    assert updated.show_english is False
    assert updated.overlay_x == 320
    assert updated.overlay_y == 880
    assert updated.overlay_width == 1120
    assert updated.overlay_locked is True
    assert updated.overlay_lines == 3
    assert updated.subtitle_mode == "fast"
    assert updated.reading_pace == "relaxed"
    assert updated.min_hold_ms == 4800
    assert updated.idle_unload_s == 300
    assert updated.hf_mirror == "on"
    assert updated.vad_aggressiveness == "fast"
    assert "logit=对数几率" in updated.glossary

    pub = updated.to_public_dict()
    assert pub["api_key"] == ""
    assert pub["api_key_set"] is True
    assert pub["api_key_masked"] == mask_api_key(secret)
    assert pub["hf_mirror_enabled"] is True
    assert pub["overlay_lines"] == 3
    assert pub["subtitle_mode"] == "fast"
    assert pub["reading_pace"] == "relaxed"
    assert pub["min_hold_ms"] == 4800
    assert pub["idle_unload_s"] == 300
    assert len(pub["glossary_items"]) == 2
    assert secret not in json.dumps(pub)

    ov_evt = updated.to_overlay_event()
    assert ov_evt["overlay_lines"] == 3
    assert ov_evt["subtitle_mode"] == "fast"
    assert ov_evt["reading_pace"] == "relaxed"
    assert ov_evt["min_hold_ms"] == 4800

    after_theme = store.update({"theme": "dark", "api_key": ""})
    assert after_theme.api_key == secret
    assert after_theme.theme == "dark"

    reloaded = SettingsStore(data_dir=tmp_path).get()
    assert reloaded.api_key == secret
    assert reloaded.overlay_width == 1120
    assert reloaded.overlay_locked is True
    assert reloaded.overlay_lines == 3
    assert reloaded.subtitle_mode == "fast"
    assert reloaded.reading_pace == "relaxed"
    assert reloaded.min_hold_ms == 4800
    assert reloaded.idle_unload_s == 300

    cleared = store.update({"clear_api_key": True})
    assert cleared.api_key == ""
    assert cleared.to_public_dict()["api_key_set"] is False


# ---------------------------------------------------------------------------
# 7. Full HTTP/SSE Server, Models/Presets, Star/Edit, Multi-Format Export, Range Media
# ---------------------------------------------------------------------------


@pytest.fixture
def studio_server(tmp_path: Path) -> ClipAtlasStudioServer:
    ui_dir = tmp_path / "ui"
    ui_dir.mkdir()
    (ui_dir / "index.html").write_text("<!doctype html><title>Studio</title>", encoding="utf-8")
    (ui_dir / "overlay.html").write_text("<!doctype html><title>Overlay</title>", encoding="utf-8")
    (ui_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")

    class _StubModel:
        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            if audio.size <= 3200:
                return [], {}
            return [_FakeWhisperSeg("Neural networks learn hierarchical representations.")], {}

    stub_asr = FasterWhisperASR(
        model_name="tiny.en",
        device_mode="cpu",
        cache_dir=tmp_path / "models",
        model_factory=lambda *a, **kw: _StubModel(),
    )

    def _stub_http(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        payload = [
            [["神经网络学习分层语义表征。", "Neural networks learn hierarchical representations."]],
            None,
            "en",
        ]
        return 200, json.dumps(payload).encode("utf-8")

    stub_translator = SubtitleTranslator(TranslatorConfig(mode="free"), http_opener=_stub_http)
    srv = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=ui_dir,
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "out",
        asr_engine=stub_asr,
        translator=stub_translator,
    )
    srv.start_in_thread()
    yield srv
    srv.shutdown()


def test_http_health_models_devices_settings_translator_test_static_and_cors(
    studio_server: ClipAtlasStudioServer,
) -> None:
    base = studio_server.base_url

    code, hdrs, health = _http_json(
        base, "GET", "/api/health", headers={"Origin": "http://127.0.0.1:9999"}
    )
    assert code == 200
    assert health["ok"] is True
    assert health["version"] == "0.3.0"
    assert health["asr_backend"] == "faster-whisper"
    assert health["memory_rss_mb"] > 0
    assert health["idle_unload_s"] == 120
    assert "cuda_runtime_installed" in health
    assert "cuda_runtime_source" in health
    assert "cuda_runtime_mb" in health
    assert "cuda_ready" in health and "asr_device_active" in health
    assert hdrs.get("Access-Control-Allow-Origin") == "http://127.0.0.1:9999"

    _, evil_hdrs, _ = _http_json(
        base, "GET", "/api/health", headers={"Origin": "https://evil.example"}
    )
    assert "Access-Control-Allow-Origin" not in evil_hdrs

    code, _, devs = _http_json(base, "GET", "/api/devices")
    assert code == 200 and devs["ok"] is True and isinstance(devs["devices"], list)

    code, _, models = _http_json(base, "GET", "/api/models")
    assert code == 200 and models["ok"] is True
    assert len(models["models"]) >= 5
    assert any(p["id"] == "deepseek" for p in models["provider_presets"])

    code, _, test_res = _http_json(
        base, "POST", "/api/translator/test", {"translator_mode": "free"}
    )
    assert code == 200 and test_res["ok"] is True
    assert test_res["zh"] == "神经网络学习分层语义表征"
    code_std, _, test_res_std = _http_json(
        base,
        "POST",
        "/api/translator/test",
        {"translator_mode": "free", "subtitle_punctuation": "standard"},
    )
    assert code_std == 200 and test_res_std["ok"] is True
    assert test_res_std["zh"] == "神经网络学习分层语义表征。"

    code, _, updated = _http_json(
        base,
        "POST",
        "/api/settings",
        {
            "overlay_font_size": 26,
            "overlay_width": 1120,
            "overlay_locked": True,
            "overlay_lines": 2,
            "api_key": "sk-secret-roundtrip-9999",
        },
    )
    assert code == 200
    assert updated["overlay_font_size"] == 26
    assert updated["overlay_width"] == 1120
    assert updated["overlay_locked"] is True
    assert updated["api_key"] == ""
    assert updated["api_key_set"] is True

    with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
        assert resp.status == 200 and "Studio" in resp.read().decode("utf-8")
    with urllib.request.urlopen(f"{base}/overlay", timeout=5) as resp:
        assert resp.status == 200 and "Overlay" in resp.read().decode("utf-8")
    with urllib.request.urlopen(f"{base}/static/app.js", timeout=5) as resp:
        assert resp.status == 200


def test_sse_mock_stream_star_edit_multiformat_exports_and_starred_atlas(
    studio_server: ClipAtlasStudioServer,
) -> None:
    base = studio_server.base_url
    secret = "sk-never-leak-into-html-555555"
    _http_json(base, "POST", "/api/settings", {"api_key": secret})

    received: list[dict[str, Any]] = []
    done_evt = threading.Event()

    def _sse_reader() -> None:
        conn = http.client.HTTPConnection(studio_server.host, studio_server.port, timeout=10)
        conn.request("GET", "/api/live/stream")
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "")
        try:
            while not done_evt.is_set():
                line = resp.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text.startswith("data: "):
                    evt = json.loads(text[6:])
                    received.append(evt)
                    finals = [
                        e for e in received if e.get("type") == "subtitle" and e.get("is_final")
                    ]
                    if len(finals) >= 4:
                        done_evt.set()
                        break
        finally:
            conn.close()

    reader = threading.Thread(target=_sse_reader, daemon=True)
    reader.start()
    time.sleep(0.15)

    code, _, start_res = _http_json(
        base, "POST", "/api/live/start", {"source_mode": "mock", "mock_interval_ms": 60}
    )
    assert code == 200 and start_res["ok"] is True

    assert done_evt.wait(timeout=8.0), f"Timed out waiting for SSE subtitles; got {received}"
    reader.join(timeout=2.0)

    assert any(e.get("type") == "status" for e in received)
    assert any(e.get("type") == "settings" for e in received)
    assert any(e.get("type") == "meter" for e in received)
    assert any(e.get("type") == "subtitle" and e.get("is_final") is False for e in received)
    final_subs = [e for e in received if e.get("type") == "subtitle" and e.get("is_final") is True]
    assert len(final_subs) >= 4

    # Star cue #1 via POST /api/live/star and edit cue #2 via POST /api/live/edit
    code, _, star_res = _http_json(base, "POST", "/api/live/star", {"id": 1, "starred": True})
    assert code == 200 and star_res["segment"]["starred"] is True

    code, _, edit_res = _http_json(
        base, "POST", "/api/live/edit", {"id": 2, "zh": "每个词元都被映射到高维词嵌入向量中。"}
    )
    assert code == 200 and edit_res["segment"]["edited"] is True
    assert edit_res["segment"]["zh"] == "每个词元都被映射到高维词嵌入向量中。"

    # Also verify PATCH /api/live/segments/3 works cleanly
    code, _, patch_res = _http_json(base, "PATCH", "/api/live/segments/3", {"starred": True})
    assert code == 200 and patch_res["segment"]["starred"] is True

    code, _, hist = _http_json(base, "GET", "/api/live/history")
    assert code == 200
    assert len(hist["segments"]) == 4
    assert hist["starred_count"] == 2

    # Multi-format export: SRT, VTT, Markdown (full & starred_only) with zero secret leak
    for fmt in ("srt", "vtt", "md"):
        code, _, fexp = _http_json(
            base,
            "POST",
            "/api/live/export-file",
            {"format": fmt, "title": "3B1B 双语笔记"},
        )
        assert code == 200, fexp
        out_p = Path(fexp["path"])
        assert out_p.is_file()
        content = out_p.read_text(encoding="utf-8")
        assert secret not in content
        if fmt == "srt":
            assert "00:00:00,000 -->" in content
            assert "高维词嵌入向量" in content
        elif fmt == "vtt":
            assert content.startswith("WEBVTT")
        elif fmt == "md":
            assert "重点标星" in content
            assert "大语言模型" in content

    # Alias POST /api/live/export with format="markdown" & starred_only=True
    code, _, md_star = _http_json(
        base,
        "POST",
        "/api/live/export",
        {"format": "markdown", "title": "精选重点", "starred_only": True},
    )
    assert code == 200 and md_star["cues"] == 2 and md_star["starred_count"] == 2
    assert "完整双语笔记" not in Path(md_star["file_path"]).read_text(encoding="utf-8")

    # Export live session -> audited bilingual clip-atlas HTML preserving starred highlights!
    code, _, exp = _http_json(
        base, "POST", "/api/live/export-atlas", {"title": "3Blue1Brown 实时双语笔记"}
    )
    assert code == 200, exp
    assert exp["ok"] is True
    assert exp["is_bilingual"] is True
    assert exp["cues"] == 4
    assert exp["starred_count"] == 2
    assert exp["chapters"] >= 1

    html_path = Path(exp["html_path"])
    html_text = html_path.read_text(encoding="utf-8")
    assert secret not in html_text
    audited_doc = audit_html(html_text)
    assert audited_doc.is_bilingual is True
    assert len(audited_doc.cues) == 4
    highlighted = [c for c in audited_doc.cues if c.is_highlight]
    assert len(highlighted) == 2

    # Recent atlases endpoint lists our export
    code, _, recent = _http_json(base, "GET", "/api/atlas/recent")
    assert code == 200 and len(recent["items"]) >= 1
    assert recent["items"][0]["title"] == "3Blue1Brown 实时双语笔记"

    with urllib.request.urlopen(f"{base}{exp['preview_url']}", timeout=5) as resp:
        assert resp.status == 200 and "3Blue1Brown" in resp.read().decode("utf-8")

    code, _, cleared = _http_json(base, "POST", "/api/live/clear", {})
    assert code == 200 and cleared["segments_count"] == 0
    _, _, hist_after = _http_json(base, "GET", "/api/live/history")
    assert hist_after["segments"] == []


def test_demo_file_ffmpeg_pipe_and_atlas_build_with_range_media(
    studio_server: ClipAtlasStudioServer, tmp_path: Path
) -> None:
    base = studio_server.base_url

    wav_samples = np.concatenate(
        [
            np.zeros(int(TARGET_SAMPLE_RATE * 0.3), dtype=np.float32),
            _sine_wave(350.0, 1.5, amp=0.25),
            np.zeros(int(TARGET_SAMPLE_RATE * 0.8), dtype=np.float32),
        ]
    )
    wav_path = _write_test_wav(tmp_path / "demo_speech.wav", wav_samples)

    code, _, started = _http_json(
        base,
        "POST",
        "/api/live/start",
        {"source_mode": "demo_file", "media_path": str(wav_path), "playback_rate": 0.0},
    )
    assert code == 200, started

    deadline = time.monotonic() + 10.0
    hist: dict[str, Any] = {}
    while time.monotonic() < deadline:
        _, _, hist = _http_json(base, "GET", "/api/live/history")
        if hist.get("segments") and not hist.get("running"):
            break
        time.sleep(0.1)

    _http_json(base, "POST", "/api/live/stop", {})
    assert len(hist.get("segments", [])) >= 1
    assert hist["segments"][0]["zh"] == "神经网络学习分层语义表征"

    # Write sibling subtitle next to wav_path to verify automatic sibling subtitle detection too!
    write_bilingual_vtt(
        [
            LiveSegment(
                id=1,
                start_ms=0,
                end_ms=1200,
                en="First sentence about transformers.",
                zh="关于变换器架构的第一句话。",
                is_final=True,
                latency_ms=80,
            ),
            LiveSegment(
                id=2,
                start_ms=1300,
                end_ms=2500,
                en="Second sentence about embeddings.",
                zh="关于词嵌入表示的第二句话。",
                is_final=True,
                latency_ms=90,
            ),
        ],
        tmp_path / "demo_speech.vtt",
    )

    code, _, built = _http_json(
        base,
        "POST",
        "/api/atlas/build",
        {
            "input_target": str(wav_path),
            "title": "WAV Atlas Auto-Sub Test",
        },
    )
    assert code == 200, built
    assert built["ok"] is True
    assert built["cues"] == 2
    assert built["is_bilingual"] is True
    assert built["media_url"] is not None

    wav_bytes = wav_path.read_bytes()
    with urllib.request.urlopen(f"{base}{built['media_url']}", timeout=5) as resp:
        assert resp.status == 200
        assert resp.headers.get("Accept-Ranges") == "bytes"
        assert resp.read() == wav_bytes

    range_req = urllib.request.Request(
        f"{base}{built['media_url']}", headers={"Range": "bytes=100-199"}
    )
    with urllib.request.urlopen(range_req, timeout=5) as resp:
        assert resp.status == 206
        assert resp.headers.get("Content-Range") == f"bytes 100-199/{len(wav_bytes)}"
        assert resp.read() == wav_bytes[100:200]

    bad_req = urllib.request.Request(
        f"{base}{built['media_url']}", headers={"Range": f"bytes={len(wav_bytes) + 50}-"}
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(bad_req, timeout=5)
    assert exc_info.value.code == 416


def test_concurrent_health_and_devices_portaudio_thread_safe(
    studio_server: ClipAtlasStudioServer,
) -> None:
    """Hammer /api/health and /api/devices?refresh=1 concurrently to verify PortAudio lock."""
    from concurrent.futures import ThreadPoolExecutor

    base = studio_server.base_url
    endpoints = ["/api/health" if i % 2 == 0 else "/api/devices?refresh=1" for i in range(12)]

    def _hit(ep: str) -> tuple[int, bool]:
        code, _, data = _http_json(base, "GET", ep)
        return code, bool(data.get("ok"))

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_hit, endpoints))

    assert len(results) == 12
    assert all(code == 200 and ok for code, ok in results)


# ---------------------------------------------------------------------------
# 8. v0.3.0 SentenceAggregator, Steady Anti-Flicker, reading_ms & ZH Typography
# ---------------------------------------------------------------------------


def test_sentence_aggregator_dangling_clause_stitching_and_safety_ceilings() -> None:
    # 1) Dangling preposition ("between") + Whisper chunk-initial capital ("A person...")
    assert (
        is_dangling_clause(
            "Imagine you happen across a short movie script that describes a scene between"
        )
        is True
    )
    assert is_dangling_clause("In other words,") is True
    assert is_dangling_clause("Dr. Smith said") is True
    assert is_dangling_clause("Large language models predict the next token.") is False

    assert split_into_sentence_units("Dr. Smith measured 3.14 volts. Then he smiled.") == [
        "Dr. Smith measured 3.14 volts.",
        "Then he smiled.",
    ]
    assert split_into_sentence_units(
        "and their AI assistant. The script has what the person asks"
    ) == [
        "and their AI assistant.",
        "The script has what the person asks",
    ]
    assert (
        stitch_english_clauses("between a per-", "person and their AI assistant.")
        == "between a person and their AI assistant."
    )
    assert (
        stitch_english_clauses("describes a scene between", "A person and their AI assistant.")
        == "describes a scene between a person and their AI assistant."
    )

    agg = SentenceAggregator(max_merge_gap_ms=2200)

    # Chunk 1 ends mid-thought on "between" -> Tier 1 holds (zero broken half-clause emitted!)
    a1 = agg.push_final(
        0, 2600, "Imagine you happen across a short movie script that describes a scene between"
    )
    assert len(a1) == 1 and a1[0].kind == "hold"
    assert agg.has_pending is True

    # Chunk 2 arrives within 2.2s gap -> stitches seamlessly into ONE complete sentence!
    a2 = agg.push_final(2750, 5200, "A person and their AI assistant.")
    assert len(a2) == 1
    assert a2[0].kind == "emit_new"
    assert a2[0].merged is True
    assert a2[0].start_ms == 0 and a2[0].end_ms == 5200
    assert (
        a2[0].en
        == "Imagine you happen across a short movie script that describes a scene between a person and their AI assistant."
    )
    assert agg.has_pending is False

    # Cross-chunk straddling split: forced_split chunk 3 + straddling chunk 4 + completing chunk 5
    agg.reset()
    s1 = agg.push_final(
        1000,
        5200,
        "Imagine you happen across a short movie script that describes a scene between a per-",
        forced_split=True,
    )
    assert len(s1) == 1 and s1[0].kind == "hold"
    s2 = agg.push_final(
        4900,
        9100,
        "person and their AI assistant. The script has what the person asks",
        forced_split=True,
    )
    assert len(s2) == 2
    assert s2[0].kind == "emit_new" and s2[0].merged is True
    assert (
        s2[0].en
        == "Imagine you happen across a short movie script that describes a scene between a person and their AI assistant."
    )
    assert s2[1].kind == "hold"
    assert s2[1].en == "The script has what the person asks"

    s3 = agg.push_final(8800, 13000, "The AI, but the AI's response has been torn off.")
    assert len(s3) == 1 and s3[0].kind == "emit_new" and s3[0].merged is True
    assert (
        s3[0].en
        == "The script has what the person asks the AI, but the AI's response has been torn off."
    )

    # Tier 2 retroactive in-place merge onto an emitted non-terminal clause (same seg_id!)
    agg.reset()
    r1 = agg.push_final(0, 2200, "Large language models predict the next token")
    assert len(r1) == 1 and r1[0].kind == "emit_new"
    agg.record_emitted(seg_id=7, start_ms=0, end_ms=2200, en=r1[0].en)
    r2 = agg.push_final(2400, 3600, "using learned probability weights.")
    assert len(r2) == 1
    assert r2[0].kind == "merge_existing"
    assert r2[0].target_seg_id == 7
    assert r2[0].merged is True
    assert (
        r2[0].en
        == "Large language models predict the next token using learned probability weights."
    )

    # Wide gap (>2.2s) does NOT merge held fragment with unrelated future speech
    agg.reset()
    agg.push_final(0, 1200, "In other words,")
    wide = agg.push_final(5000, 7500, "Attention layers update token vectors.")
    assert len(wide) == 2
    assert wide[0].kind == "emit_new" and wide[0].en == "In other words,"
    assert wide[1].kind == "emit_new" and wide[1].en == "Attention layers update token vectors."

    # Silence stale flush & explicit EOF flush guarantee zero lost clauses
    agg.reset()
    agg.push_final(0, 1100, "Because the model sees")
    assert agg.flush_if_stale(silent_seconds=0.5) is None
    stale = agg.flush_if_stale(silent_seconds=2.0)
    assert stale is not None and stale.kind == "emit_new" and stale.en == "Because the model sees"
    assert agg.flush() is None

    # LocalAgreementTracker content-matched prefix stripping NEVER drops words if Whisper shifts
    tracker = LocalAgreementTracker()
    tracker.update("person and their AI assistant. The script has")
    u2 = tracker.update("person and their AI assistant. The script has what")
    assert u2.flush_clause == "person and their AI assistant."
    # Final decode omitted the flushed prefix completely -> must preserve ALL words!
    rem = tracker.finalize("The script has what the person asks")
    assert rem == "The script has what the person asks"


def test_steady_mode_anti_flicker_vs_fast_mode_and_reading_ms(tmp_path: Path) -> None:
    # 1) compute_reading_ms exact bounds & scaling
    assert compute_reading_ms("大语言模型", is_final=False) == 0
    assert compute_reading_ms("你好世界", is_final=True) == 2400
    assert compute_reading_ms("大语言模型预测下一个词元。", is_final=True) == 13 * 185 + 1250
    assert (
        compute_reading_ms(
            "这是一段非常非常长的测试中文字幕内容用来验证最长阅读停留上限是否被安全限制。" * 2,
            is_final=True,
        )
        == 6200
    )
    assert (
        2400
        <= compute_reading_ms("", "Large language models predict the next token.", is_final=True)
        <= 6200
    )

    # 2) Steady mode: zero draft translations, dangling clause stitched & translated ONCE!
    translate_calls: list[str] = []

    def _counting_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        q_text = parsed.get("q", [""])[0]
        translate_calls.append(q_text)
        payload = [
            [["想象一下，你偶然发现一个描述人与 AI 助手之间场景的简短电影剧本。", q_text]],
            None,
            "en",
        ]
        return 200, json.dumps(payload).encode("utf-8")

    # Sequence of ASR results: interim draft -> dangling final -> completing final
    asr_outputs = [
        "Imagine a script that describes",
        "Imagine a script that describes a scene between",
        "A person and their AI assistant.",
    ]
    call_idx = {"n": 0}

    class _SeqModel:
        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            if audio.size <= 3200:
                return [], {}
            idx = min(call_idx["n"], len(asr_outputs) - 1)
            call_idx["n"] += 1
            return [_FakeWhisperSeg(asr_outputs[idx])], {}

    store = SettingsStore(data_dir=tmp_path)
    assert store.get().subtitle_mode == "fast"
    store.update({"subtitle_mode": "steady"})
    assert store.get().subtitle_mode == "steady"
    broadcaster = SSEBroadcaster()
    sub_q = broadcaster.subscribe()

    asr = FasterWhisperASR(
        model_name="tiny.en",
        device_mode="cpu",
        cache_dir=tmp_path / "models",
        model_factory=lambda *a, **kw: _SeqModel(),
    )
    translator = SubtitleTranslator(TranslatorConfig(mode="free"), http_opener=_counting_opener)
    ctrl = LivePipelineController(
        settings_store=store, broadcaster=broadcaster, asr_engine=asr, translator=translator
    )

    # Inject controlled VAD segments directly through the real worker pipeline!
    ctrl._session_token = 1
    ctrl._running = True
    t_tr = threading.Thread(target=ctrl._translate_worker_loop, args=(1,), daemon=True)
    t_asr = threading.Thread(target=ctrl._asr_worker_loop, args=(1,), daemon=True)
    t_tr.start()
    t_asr.start()

    from backend.audio_capture import AudioSegment
    from backend.live_pipeline import _EOFMarker

    sample_audio = _sine_wave(300.0, 1.0, amp=0.2)
    ctrl._asr_queue.put(AudioSegment(audio=sample_audio, start_ms=0, end_ms=1000, is_final=False))
    ctrl._asr_queue.put(AudioSegment(audio=sample_audio, start_ms=0, end_ms=2600, is_final=True))
    ctrl._asr_queue.put(AudioSegment(audio=sample_audio, start_ms=2800, end_ms=5200, is_final=True))
    ctrl._asr_queue.put(_EOFMarker(session_token=1))
    t_asr.join(timeout=5.0)
    t_tr.join(timeout=5.0)

    events: list[dict[str, Any]] = []
    while not sub_q.empty():
        ev = sub_q.get_nowait()
        if ev is not None:
            events.append(ev)

    drafts = [e for e in events if e.get("type") == "subtitle" and not e.get("is_final")]
    assert len(drafts) >= 1
    assert all(
        d["zh"] == "" and d["is_draft_only"] is True and d["reading_ms"] == 0 for d in drafts
    )

    # ONLY ONE translator HTTP call was made — for the COMPLETE stitched sentence!
    assert len(translate_calls) == 1
    assert (
        translate_calls[0]
        == "Imagine a script that describes a scene between a person and their AI assistant."
    )

    hist = ctrl.get_history()
    assert len(hist["segments"]) == 1
    seg = hist["segments"][0]
    assert seg["merged"] is True
    assert 2400 <= seg["reading_ms"] <= 6200
    assert "AI 助手" in seg["zh"]

    # 3) Fast mode throttles interim ZH draft translations to >= 1.2s minimum interval
    fast_calls: list[str] = []

    def _fast_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        q_text = parsed.get("q", [""])[0]
        fast_calls.append(q_text)
        payload = [[["草稿译文", q_text]], None, "en"]
        return 200, json.dumps(payload).encode("utf-8")

    ctrl.translator = SubtitleTranslator(TranslatorConfig(mode="free"), http_opener=_fast_opener)
    store.update({"subtitle_mode": "fast"})
    ctrl.apply_settings(store.get())
    ctrl._session_token = 2
    ctrl._running = True
    ctrl._last_draft_translate_ts = 0.0
    t_tr2 = threading.Thread(target=ctrl._translate_worker_loop, args=(2,), daemon=True)
    t_tr2.start()
    # Two rapid drafts 50ms apart -> only FIRST queues translation; second is throttled!
    ctrl._emit_interim_draft(
        session_token=2, start_ms=0, end_ms=800, en="Draft one spoken", asr_ms=20, device="cpu"
    )
    ctrl._emit_interim_draft(
        session_token=2,
        start_ms=0,
        end_ms=1100,
        en="Draft one spoken fast",
        asr_ms=20,
        device="cpu",
    )
    ctrl._translate_queue.put(_EOFMarker(session_token=2))
    t_tr2.join(timeout=4.0)
    assert len(fast_calls) == 1
    ctrl.close()


def test_translator_normalize_zh_subtitle() -> None:
    assert normalize_zh_subtitle("堆叠数十层Transformer模块后，原始文本转化为语义表征。") == (
        "堆叠数十层 Transformer 模块后，原始文本转化为语义表征。"
    )
    assert normalize_zh_subtitle("描述 了 之间 的 场景") == "描述了之间的场景"
    assert (
        normalize_zh_subtitle("大语言模型，，预测下一个词元，。") == "大语言模型，预测下一个词元。"
    )
    assert normalize_zh_subtitle("你好世界!") == "你好世界！"
    assert normalize_zh_subtitle("使用v0.3.0版本发布。") == "使用 v0.3.0 版本发布。"
    assert normalize_zh_subtitle("Pure English stays intact.") == "Pure English stays intact."


# ---------------------------------------------------------------------------
# 9. v0.3.0 Low-Memory Unload, Idle Timer, RSS, AV Guard, Native WAV & Runtime API
# ---------------------------------------------------------------------------


def test_asr_unload_idle_timer_memory_rss_av_guard_and_native_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Win32 ctypes RSS works with zero psutil dependency
    rss = get_process_memory_rss_mb()
    assert isinstance(rss, float) and rss > 0.0

    # 2) FasterWhisperASR.unload() releases model reference cleanly
    class _DummyModel:
        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            return [], {}

    asr = FasterWhisperASR(
        model_name="tiny.en",
        device_mode="cpu",
        cache_dir=tmp_path / "models",
        model_factory=lambda *a, **kw: _DummyModel(),
    )
    asr.ensure_loaded()
    assert asr.is_loaded is True
    assert asr.active_device == "cpu"
    assert asr.unload() is True
    assert asr.is_loaded is False
    assert asr.active_device == "idle"
    assert asr.active_device_label == "未加载"
    assert asr.unload() is False

    # 3) Idle auto-unload timer unloads model automatically when idle_unload_s=1
    store = SettingsStore(data_dir=tmp_path)
    store.update({"idle_unload_s": 1})
    broadcaster = SSEBroadcaster()
    ctrl = LivePipelineController(settings_store=store, broadcaster=broadcaster, asr_engine=asr)
    ctrl.asr.ensure_loaded()
    assert ctrl.asr.is_loaded is True
    ctrl.stop()  # arms 1-second idle timer
    deadline = time.monotonic() + 3.5
    while time.monotonic() < deadline and ctrl.asr.is_loaded:
        time.sleep(0.08)
    assert ctrl.asr.is_loaded is False
    ctrl.close()

    # 4) ensure_faster_whisper_av_guard() works cleanly when PyAV is omitted
    orig_av = sys.modules.pop("av", None)
    orig_find_spec = backend_pkg.importlib.util.find_spec
    try:
        monkeypatch.setattr(
            backend_pkg.importlib.util,
            "find_spec",
            lambda name, *a, **kw: None if name == "av" else orig_find_spec(name, *a, **kw),
        )
        has_real_av = ensure_faster_whisper_av_guard()
        assert has_real_av is False
        assert is_av_available() is False
        assert "av" in sys.modules
        with pytest.raises(ImportError, match="PyAV"):
            sys.modules["av"].open("dummy.mp4")
    finally:
        sys.modules.pop("av", None)
        if orig_av is not None:
            sys.modules["av"] = orig_av

    # 5) MediaFileAudioSource streams .wav natively via stdlib wave even WITHOUT ffmpeg!
    monkeypatch.setattr(audio_capture, "resolve_binary", lambda _name: None)
    wav_samples = _sine_wave(440.0, 0.5, amp=0.3)
    wav_path = _write_test_wav(tmp_path / "native_no_ffmpeg.wav", wav_samples)
    chunks: list[np.ndarray] = []
    eof_evt = threading.Event()
    src = MediaFileAudioSource(
        wav_path,
        on_pcm=chunks.append,
        on_eof=eof_evt.set,
        playback_rate=0.0,
        ffmpeg_bin="nonexistent_ffmpeg_bin",
    )
    src.start()
    assert eof_evt.wait(timeout=4.0)
    src.stop()
    combined = np.concatenate(chunks)
    assert abs(combined.size - 8000) <= 10


def test_runtime_endpoints_status_release_memory_and_cuda_install_remove(
    studio_server: ClipAtlasStudioServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = studio_server.base_url

    # 1) /api/health returns ok=True even when ffmpeg is absent on a bare Win11 machine
    monkeypatch.setattr(server_mod, "resolve_binary", lambda _name: None)
    code, _, health_no_ff = _http_json(base, "GET", "/api/health")
    assert code == 200 and health_no_ff["ok"] is True and health_no_ff["ffmpeg_ok"] is False

    # 2) GET /api/runtime/status exposes complete v0.3.0 telemetry
    code, _, rt_status = _http_json(base, "GET", "/api/runtime/status")
    assert code == 200 and rt_status["ok"] is True
    assert rt_status["version"] == "0.3.0"
    assert rt_status["memory_rss_mb"] > 0
    assert rt_status["idle_unload_s"] == 120
    assert rt_status["cuda_runtime_installed"] is False
    assert rt_status["cuda_runtime_mb"] == 0.0
    assert "cuda_runtime_dir" in rt_status

    # 3) POST /api/runtime/release-memory unloads loaded model cleanly when idle, 409 when running
    _http_json(base, "POST", "/api/settings", {"asr_model": "tiny.en", "device_mode": "cpu"})
    studio_server.ctx.pipeline.asr.ensure_loaded()
    assert studio_server.ctx.pipeline.asr.is_loaded is True

    code, _, start_mock = _http_json(
        base, "POST", "/api/live/start", {"source_mode": "mock", "mock_interval_ms": 500}
    )
    assert code == 200 and start_mock["ok"] is True
    code_busy, _, busy_res = _http_json(base, "POST", "/api/runtime/release-memory", {})
    assert code_busy == 409 and busy_res["ok"] is False
    _http_json(base, "POST", "/api/live/stop", {})

    code_rel, _, rel = _http_json(base, "POST", "/api/runtime/release-memory", {})
    assert code_rel == 200 and rel["ok"] is True
    assert rel["unloaded"] is True
    assert rel["asr_model_loaded"] is False
    # Must report truthful resident private memory (never an artificial ~1 MB WS-flush plunge!)
    assert rel["memory_rss_mb"] >= 10.0

    # 4) On-demand CUDA runtime install & remove via synthetic wheel (offline, zero network!)
    fake_whl = tmp_path / "nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl"
    with zipfile.ZipFile(fake_whl, "w") as zf:
        zf.writestr("nvidia/cublas/bin/cublas64_12.dll", b"MZ" + b"\x00" * 131072)
        zf.writestr("nvidia/cublas/bin/cublasLt64_12.dll", b"MZ" + b"\x00" * 262144)
        zf.writestr("nvidia/cublas/include/unused.h", b"// should NOT be extracted")

    sub_q = studio_server.ctx.broadcaster.subscribe()
    try:
        code_inst, _, inst = _http_json(
            base,
            "POST",
            "/api/runtime/install-cuda",
            {"local_wheel_path": str(fake_whl), "sync": True},
        )
        assert code_inst == 200, inst
        assert inst["ok"] is True
        assert inst["cuda_runtime_installed"] is True
        assert inst["cuda_runtime_mb"] > 0.0

        rt_dir = Path(inst["cuda_runtime_dir"])
        assert (rt_dir / "cublas64_12.dll").is_file()
        assert (rt_dir / "cublasLt64_12.dll").is_file()
        assert not (rt_dir / "unused.h").exists()

        # Verify SSE runtime_progress events streamed cleanly
        rt_events: list[dict[str, Any]] = []
        while not sub_q.empty():
            ev = sub_q.get_nowait()
            if ev and ev.get("type") == "runtime_progress":
                rt_events.append(ev)
        assert any(e["task"] == "cuda" and e["stage"] == "extracting" for e in rt_events)
        assert any(
            e["task"] == "cuda" and e["stage"] == "ready" and e["percent"] == 100 for e in rt_events
        )

        # Verify POST /api/runtime/remove-cuda reclaims disk cleanly
        code_rm, _, rm = _http_json(base, "POST", "/api/runtime/remove-cuda", {})
        assert code_rm == 200 and rm["ok"] is True
        assert rm["removed"] is True
        assert rm["cuda_runtime_installed"] is False
        assert rm["cuda_runtime_mb"] == 0.0
        assert not (rt_dir / "cublas64_12.dll").exists()

        # Verify deferred cleanup marker deletes DLLs on startup before DLLs load
        (rt_dir / "cublas64_12.dll").write_bytes(b"locked-in-prev-session")
        (rt_dir / CUDA_PENDING_REMOVE_MARKER).write_text("1", encoding="utf-8")
        assert cleanup_deferred_cuda_runtime(data_dir=studio_server.ctx.data_dir) is True
        assert not (rt_dir / "cublas64_12.dll").exists()
        assert not (rt_dir / CUDA_PENDING_REMOVE_MARKER).exists()
    finally:
        studio_server.ctx.broadcaster.unsubscribe(sub_q)


# ---------------------------------------------------------------------------
# 10. Phase-2 Regression & Mutant-Killer Suite (LivePipeline + ASREngine)
# ---------------------------------------------------------------------------


def test_live_pipeline_bugfixes_thread_safety_eof_retranslate_and_clamp(
    tmp_path: Path,
) -> None:
    import backend.live_pipeline as lp_mod
    from backend.audio_capture import AudioSegment
    from backend.live_pipeline import _EOFMarker, _parse_hf_mirror, is_hard_dangling_clause

    # 1) _clamp_float / _clamp_int / _parse_optional_coord handle inf/nan without OverflowError
    store = SettingsStore(data_dir=tmp_path / "cfg_inf")
    before = store.get()
    after = store.update(
        {
            "overlay_font_size": "inf",
            "overlay_x": "1e400",
            "overlay_y": "-inf",
            "overlay_opacity": "inf",
            "chunk_seconds": "nan",
            "api_model": "",
            "idle_unload_s": 0,
        }
    )
    assert after.overlay_font_size == before.overlay_font_size
    assert after.overlay_x == before.overlay_x
    assert after.overlay_y == before.overlay_y
    assert after.overlay_opacity == before.overlay_opacity
    assert after.chunk_seconds == before.chunk_seconds
    assert after.api_model == before.api_model
    assert after.idle_unload_s == 0

    # Corrupted settings_schema_version in settings.json migrates safely instead of crashing
    bad_dir = tmp_path / "cfg_bad_ver"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "settings.json").write_text(
        json.dumps(
            {
                "settings_schema_version": "corrupted",
                "chunk_seconds": 4.2,
                "subtitle_mode": "steady",
            }
        ),
        encoding="utf-8",
    )
    migrated = SettingsStore(data_dir=bad_dir).get()
    assert migrated.chunk_seconds == 2.4
    assert migrated.subtitle_mode == "fast"

    # _parse_hf_mirror variants
    assert _parse_hf_mirror(True, "auto") == "on"
    assert _parse_hf_mirror(False, "auto") == "off"
    assert _parse_hf_mirror("auto", "off") == "auto"
    assert _parse_hf_mirror("0", "auto") == "off"
    assert _parse_hf_mirror("1", "auto") == "on"
    assert _parse_hf_mirror("weird", "auto") == "auto"

    # 2) split_into_sentence_units preserves mid-sentence ellipses; has_terminal_sentence_punct edge cases
    assert split_into_sentence_units("I was thinking... maybe we should wait.") == [
        "I was thinking... maybe we should wait."
    ]
    assert lp_mod.has_terminal_sentence_punct("") is False
    assert lp_mod.has_terminal_sentence_punct("Wait...") is False
    assert lp_mod.has_terminal_sentence_punct("Dr.") is False
    assert is_hard_dangling_clause("") is False

    # compute_reading_ms Latin token * 2 weight (5 CJK chars + 2 Latin tokens * 2 = 9 units)
    assert compute_reading_ms("使用 GPU 加速", is_final=True) == max(2400, (4 + 2) * 185 + 1250)
    assert (
        compute_reading_ms("使用 Transformer 和 PyTorch 加速", is_final=True)
        == (5 + 4) * 185 + 1250
    )

    # 3) SentenceAggregator: Step 2 duplicate dropped + thread-safety under concurrent access + micro-hold boundaries
    agg = SentenceAggregator(max_merge_gap_ms=2200, micro_hold_timeout_s=0.9)
    agg.record_emitted(
        seg_id=1, start_ms=0, end_ms=2000, en="Large language models predict next token"
    )
    assert agg.push_final(2100, 2600, "predict next token") == []

    # Exact retro_gap boundary (gap_ms == 1600 in fast mode)
    agg.reset()
    agg.record_emitted(seg_id=2, start_ms=0, end_ms=2000, en="Models predict next token")
    m_edge = agg.push_final(3600, 4200, "cleanly.", allow_pending_hold=False)
    assert len(m_edge) == 1 and m_edge[0].kind == "merge_existing"

    # Micro-hold effective_silence_timeout_s & is_stale_by_wall_clock & non-rehold
    agg.reset()
    agg.push_final(0, 800, "Because the", allow_pending_hold=False, now_mono=10.0)
    assert agg.effective_silence_timeout_s == 0.75
    assert agg.is_stale_by_wall_clock(10.5) is False
    assert agg.is_stale_by_wall_clock(10.95) is True
    out_mh = agg.push_final(900, 1400, "model is", allow_pending_hold=False, now_mono=10.4)
    assert len(out_mh) == 1 and out_mh[0].kind == "emit_new"  # micro-hold emits, never re-holds

    # Steady-mode wall-clock staleness
    agg.reset()
    agg.push_final(0, 800, "Because the", allow_pending_hold=True, now_mono=20.0)
    assert agg.is_stale_by_wall_clock(21.0) is False
    assert agg.is_stale_by_wall_clock(23.0) is True

    # Multi-thread stress on SentenceAggregator (zero AttributeError!)
    agg.reset()
    errors: list[Exception] = []

    def _writer() -> None:
        try:
            for i in range(400):
                agg.push_final(i * 100, i * 100 + 80, "Because the", allow_pending_hold=True)
                agg.flush()
        except Exception as exc:
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(400):
                _ = agg.has_pending
                _ = agg.pending_text
                _ = agg.effective_silence_timeout_s
                _ = agg.is_stale_by_wall_clock()
        except Exception as exc:
            errors.append(exc)

    tw = threading.Thread(target=_writer)
    tr_th = threading.Thread(target=_reader)
    tw.start()
    tr_th.start()
    tw.join(timeout=5.0)
    tr_th.join(timeout=5.0)
    assert errors == []

    # 4) LocalAgreementTracker: comma-split on 18+ words, prefix update, short hypothesis
    tracker = LocalAgreementTracker()
    long_run = (
        "When large language models process very long context windows during streaming inference, "
        "every single attention layer updates representations smoothly"
    )
    tracker.update(long_run)
    u_long = tracker.update(long_run)
    assert u_long.flush_clause is not None and u_long.flush_clause.endswith(",")
    assert u_long.changed is True
    # Shorter follow-up than confirmed_len falls back to words cleanly
    tracker2 = LocalAgreementTracker()
    tracker2.update("one two three four five")
    tracker2.update("one two three four five")
    u_short = tracker2.update("one two")
    assert u_short.display_text == "one two"

    # 5) _handle_media_eof on FULL _asr_queue MUST NOT raise queue.Full and delivers _EOFMarker!
    broadcaster = SSEBroadcaster()
    ctrl = LivePipelineController(
        settings_store=store,
        broadcaster=broadcaster,
        asr_engine=FasterWhisperASR(
            model_name="tiny.en",
            device_mode="cpu",
            cache_dir=tmp_path / "models",
            model_factory=lambda *a, **kw: type(
                "M", (), {"transcribe": lambda self, *a, **kw: ([], {})}
            )(),
        ),
        translator=SubtitleTranslator(
            TranslatorConfig(
                mode="openai",
                api_base="https://api.example.com/v1",
                api_key="sk-test-bad",
                api_model="deepseek-chat",
                fallback_to_free=False,
            ),
            http_opener=lambda req, t: (401, b'{"error":"unauthorized"}'),
        ),
    )
    ctrl._running = True
    ctrl._session_token = 7
    dummy_seg = AudioSegment(
        audio=np.zeros(1600, dtype=np.float32), start_ms=0, end_ms=100, is_final=False
    )
    while not ctrl._asr_queue.full():
        ctrl._asr_queue.put_nowait(dummy_seg)
    ctrl._handle_media_eof(7)
    drained = []
    while not ctrl._asr_queue.empty():
        drained.append(ctrl._asr_queue.get_nowait())
    assert any(isinstance(x, _EOFMarker) and x.session_token == 7 for x in drained)

    # 6) _has_earlier_unready_segment_locked MUST NOT stall 600ms on failed/empty non-translating cue!
    ctrl._segments = [
        LiveSegment(
            id=1,
            start_ms=0,
            end_ms=1000,
            en="Failed earlier cue.",
            zh="",
            is_final=True,
            latency_ms=10,
            translating=False,
        ),
        LiveSegment(
            id=2,
            start_ms=1100,
            end_ms=2000,
            en="Second cue.",
            zh="初稿",
            is_final=True,
            latency_ms=10,
            translating=False,
        ),
    ]
    assert ctrl._has_earlier_unready_segment_locked(2) is False
    ctrl._segments[0] = LiveSegment(
        id=1,
        start_ms=0,
        end_ms=1000,
        en="Still translating.",
        zh="",
        is_final=True,
        latency_ms=10,
        translating=True,
    )
    assert ctrl._has_earlier_unready_segment_locked(2) is True

    # 7) retranslate_segments on 100% API failure MUST return ok=False and updated=0 (NOT ok=True!)
    ctrl._segments = [
        LiveSegment(
            id=1,
            start_ms=0,
            end_ms=1000,
            en="Sentence one.",
            zh="旧译文一",
            is_final=True,
            latency_ms=10,
        ),
        LiveSegment(
            id=2,
            start_ms=1100,
            end_ms=2000,
            en="Sentence two.",
            zh="旧译文二",
            is_final=True,
            latency_ms=10,
        ),
    ]
    ret_fail = ctrl.retranslate_segments()
    assert ret_fail["ok"] is False
    assert ret_fail["updated"] == 0
    assert "401" in ret_fail["error"]
    assert ctrl.get_history()["segments"][0]["zh"] == "旧译文一"

    # All-edited retranslate returns ok=True, updated=0, skipped_edited=2
    ctrl.edit_segment(1, zh="手动一")
    ctrl.edit_segment(2, zh="手动二")
    ret_ed = ctrl.retranslate_segments()
    assert ret_ed["ok"] is True and ret_ed["updated"] == 0 and ret_ed["skipped_edited"] == 2

    # star_segment toggle (starred=None) & _emit_segment_direct draft NOT appended to _segments
    s_tog = ctrl.star_segment(1)
    assert s_tog["segment"]["starred"] is True
    s_tog2 = ctrl.star_segment(1)
    assert s_tog2["segment"]["starred"] is False
    before_len = len(ctrl._segments)
    draft_direct = ctrl._emit_segment_direct(0, 500, "Draft only", "", False, 10)
    assert draft_direct.translating is False
    assert len(ctrl._segments) == before_len

    # _on_meter_frame throttles rapid meter frames (< 85ms)
    sub_q = broadcaster.subscribe()
    ctrl._last_meter_emit = 0.0
    m_frame = AudioMeterFrame(rms=0.2, peak=0.4, speaking=True, silent_seconds=0.0)
    ctrl._on_meter_frame(m_frame)
    ctrl._on_meter_frame(m_frame)
    meter_evts = []
    while not sub_q.empty():
        ev = sub_q.get_nowait()
        if ev and ev.get("type") == "meter":
            meter_evts.append(ev)
    assert len(meter_evts) == 1

    # _shutdown_workers on saturated _asr_queue preserves _translate_queue & _refine_queue
    ctrl._translate_queue.put_nowait("keep-tr")  # type: ignore[arg-type]
    ctrl._refine_queue.put_nowait("keep-ref")  # type: ignore[arg-type]
    while not ctrl._asr_queue.full():
        ctrl._asr_queue.put_nowait(dummy_seg)
    gate = threading.Event()
    dummy_worker = threading.Thread(target=lambda: gate.wait(timeout=2.0), daemon=True)
    dummy_worker.start()
    ctrl._asr_thread = dummy_worker
    gate.set()
    ctrl._shutdown_workers(flush_vad=False)
    assert ctrl._translate_queue.get_nowait() == "keep-tr"
    assert ctrl._refine_queue.get_nowait() == "keep-ref"
    ctrl.close()


def test_asr_engine_bugfixes_cuda_runtime_fallback_prompt_and_hallucinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.asr_engine import (
        _dir_size_mb,
        _find_cached_model_snapshot,
        _has_repetition_hallucination,
        _query_nvidia_smi,
        _shorten_gpu_name,
        build_whisper_prompt,
        is_model_cached,
    )

    # 1) Anchored URL hallucination filter preserves real sentences containing URLs
    assert (
        filter_whisper_hallucination(
            "You can download the weights from https://huggingface.co/models today.",
            rms=0.2,
        )
        == "You can download the weights from https://huggingface.co/models today."
    )
    assert filter_whisper_hallucination("Visit www.amara.org.", rms=0.2) == ""
    assert filter_whisper_hallucination("https://amara.org/en", rms=0.2) == ""
    assert filter_whisper_hallucination("", rms=0.2) == ""
    assert filter_whisper_hallucination("a", rms=0.01) == ""
    assert filter_whisper_hallucination("a", rms=0.1) == "a"

    # 2) _has_repetition_hallucination exact boundaries
    assert _has_repetition_hallucination("the the the") is False
    assert _has_repetition_hallucination("the the the the") is True
    assert _has_repetition_hallucination("hello world hello world") is False
    assert _has_repetition_hallucination("hello world hello world hello world") is True

    # 3) build_whisper_prompt comment/blank skip & exact glossary char budget
    prompt = build_whisper_prompt(
        "Prior trailing context here.",
        glossary="# comment line\n\nalpha=甲\nbeta=乙\ngamma=丙\ndelta=丁",
        max_glossary_chars=18,
    )
    assert prompt is not None
    assert "alpha" in prompt and "beta" in prompt
    assert "delta" not in prompt  # exceeded 18-char glossary budget!
    assert "Prior trailing context here." in prompt

    # 4) GPUInfo status strings, _shorten_gpu_name, decimal VRAM from nvidia-smi, cache helpers
    assert _shorten_gpu_name("NVIDIA GeForce RTX 5060 Laptop GPU") == "RTX 5060"
    assert "CPU int8" in GPUInfo(False, "", 0, False, 0).cuda_status_text
    assert (
        "缺少 cuBLAS" in GPUInfo(True, "NVIDIA GeForce RTX 4060", 1, False, 8192).cuda_status_text
    )

    fake_proc = type("P", (), {"returncode": 0, "stdout": "NVIDIA GeForce RTX 5060, 8151.5\n"})()
    monkeypatch.setattr(asr_engine.subprocess, "run", lambda *a, **kw: fake_proc)
    assert _query_nvidia_smi() == ("NVIDIA GeForce RTX 5060", 8151)

    snap_dir = tmp_path / "cache" / "models--Systran--faster-whisper-tiny.en" / "snapshots" / "s1"
    snap_dir.mkdir(parents=True)
    (snap_dir / "model.bin").write_bytes(b"X" * (2 * 1024 * 1024))
    assert (
        _find_cached_model_snapshot("tiny.en", cache_dir=tmp_path / "cache") == snap_dir.resolve()
    )
    assert is_model_cached("tiny.en", cache_dir=tmp_path / "cache") is True
    assert _dir_size_mb(snap_dir) == 2.0

    # 5) FasterWhisperASR: invalid model defaults, configure(), NaN & short audio guard,
    #    runtime CUDA->CPU fallback unloads CUDA model & respects concurrent unload!
    monkeypatch.setattr(
        asr_engine,
        "detect_gpu_info",
        lambda force_refresh=False: GPUInfo(True, "NVIDIA GeForce RTX 5060", 1, True, 8151),
    )

    unloaded_calls: list[bool] = []
    seen_kwargs: list[dict[str, Any]] = []

    class _InnerCT2:
        def unload_model(self, to_cpu: bool = False) -> None:
            unloaded_calls.append(to_cpu)

    class _RuntimeFailCudaModel:
        def __init__(self, device: str) -> None:
            self.device = device
            self.model = _InnerCT2()

        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            seen_kwargs.append({"device": self.device, **kwargs})
            if audio.size <= 3200:
                return [], {}
            if self.device == "cuda":
                raise RuntimeError("CUDA out of memory during decode")
            return [
                _FakeWhisperSeg("Recovered on CPU cleanly.", no_speech_prob=0.55, avg_logprob=-0.95)
            ], {}

    asr = FasterWhisperASR(
        model_name="nonexistent-model",
        device_mode="auto",
        hf_mirror="auto",
        cache_dir=tmp_path / "models",
        model_factory=lambda ref, **kw: _RuntimeFailCudaModel(kw["device"]),
    )
    assert asr.model_name == "base.en"
    asr.configure(device_mode="cuda", hf_mirror="on")
    assert asr.device_mode == "cuda" and asr.hf_mirror == "on"

    # Short audio & NaN audio return empty ASRResult without invoking model
    r_short = asr.transcribe(np.ones(800, dtype=np.float32))
    assert r_short.text == "" and r_short.elapsed_ms == 0
    r_nan = asr.transcribe(np.full(4000, np.nan, dtype=np.float32))
    assert r_nan.text == "" and r_nan.elapsed_ms == 0
    assert asr.is_loaded is False

    # First ensure_loaded succeeds on CUDA (warmup passes) -> label shows CUDA
    assert asr.ensure_loaded() == "cuda"
    assert "CUDA" in asr.active_device_label

    # Real transcribe fails on CUDA -> unloads old CUDA model, falls back to CPU int8!
    r_rec = asr.transcribe(_sine_wave(300.0, 1.0, amp=0.2))
    assert r_rec.device == "cpu"
    assert r_rec.text == "Recovered on CPU cleanly."
    assert 0 <= r_rec.elapsed_ms < 5000
    assert unloaded_calls == [False]
    assert any(
        k["device"] == "cuda" and k.get("beam_size") == 2
        for k in seen_kwargs
        if k.get("no_repeat_ngram_size")
    )
    assert any(
        k["device"] == "cpu" and k.get("beam_size") == 1
        for k in seen_kwargs
        if k.get("no_repeat_ngram_size")
    )

    # Concurrent unload() during CUDA failure must NOT resurrect unloaded model!
    asr.unload()
    asr.configure(device_mode="cuda")
    assert asr.ensure_loaded() == "cuda"
    orig_model = asr._model

    class _UnloadMidDecodeModel:
        model = _InnerCT2()

        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            asr.unload()
            raise RuntimeError("CUDA died after unload")

    asr._model = _UnloadMidDecodeModel()
    r_unloaded = asr.transcribe(_sine_wave(300.0, 1.0, amp=0.2))
    assert r_unloaded.text == ""
    assert asr.is_loaded is False
    del orig_model
