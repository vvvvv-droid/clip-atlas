"""Comprehensive v2 Translation Fluency, Concurrency, Resilience & Contract QA Suite.

Covers all Phase 3 Zero-Bug Acceptance Checklist gates:
- Zero-HTTP fast guards (empty, already-Chinese, pure numbers/symbols/URLs)
- ASR stutter & filler cleanup (preserving semantic discourse markers)
- Glossary pre/post enforcement (singular/plural/case/keep-English, free & LLM parity)
- Netflix subtitle typography (`clean` vs `standard`)
- Structured XML `<glossary>/<context>/<current>` framing, 4 Style Profiles,
  HY-MT1.5 / Qwen-MT / Qwen3 `think: false` adapters, localhost no-key & zero cloud-key leak
- Adversarial & malformed LLM output sanitization / validation + circuit breaker + free_fallback
- Context-fingerprinted bounded LRU cache & secret redaction everywhere
- Concurrency: out-of-order Pass-1/Pass-2 ordering, Two-Pass skipping edited/stale cues,
  session_token fencing, 10x start/stop/clear restart lifecycle stress
- SentenceAggregator fast-mode micro-hold & Tier-2 dangling merge
- Local server auto-detection (`detect_local_servers`), managed LocalMT status/mock lifecycle/stop
- Full HTTP/SSE contract tests (`/api/translator/presets`, `/api/translator/test` aliases,
  `/api/translator/detect-local`, `/api/translator/local-mt/*`, `/api/live/retranslate`,
  `/api/settings` additive fields & clamping)
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from backend.asr_engine import FasterWhisperASR, build_whisper_prompt
from backend.audio_capture import AudioSegment
from backend.live_pipeline import (
    LivePipelineController,
    SentenceAggregator,
    SettingsStore,
    SSEBroadcaster,
    _EOFMarker,
    is_hard_dangling_clause,
)
from backend.local_mt import LocalMTManager, detect_local_servers
from backend.server import create_server
from backend.translator import (
    DEFAULT_TECH_GLOSSARY,
    SubtitleTranslator,
    TranslatorConfig,
    apply_glossary_postprocess,
    clean_asr_english,
    is_already_chinese,
    is_localhost_url,
    is_non_translatable_passthrough,
    normalize_zh_subtitle,
    parse_glossary,
)

SECRET_KEY = "sk-v2-ultra-secret-token-77889900"


@dataclass
class _FakeWhisperSeg:
    text: str
    no_speech_prob: float = 0.05
    avg_logprob: float = -0.2
    compression_ratio: float = 1.2


def _http_json(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# 1. Zero-HTTP Fast Guards (Empty, Already-Chinese, Pure Numbers/Symbols/URLs)
# ---------------------------------------------------------------------------


def test_zero_http_fast_guards_empty_chinese_numbers_urls() -> None:
    calls: list[str] = []

    def _forbid_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        calls.append(req.full_url)
        raise AssertionError(f"Unexpected HTTP call for fast-guard input: {req.full_url}")

    tr = SubtitleTranslator(
        TranslatorConfig(mode="free", glossary=DEFAULT_TECH_GLOSSARY),
        http_opener=_forbid_opener,
    )

    # Empty & whitespace -> ""
    for blank in ("", "   ", "\t\n  "):
        r = tr.translate(blank)
        assert r.zh == ""
        assert r.error is None
        assert r.elapsed_ms == 0

    # Already-Chinese (EDGE-04 regression guard: verbatim, 0 HTTP, zero corruption)
    zh_in = "这句字幕本身已经是地道的简体中文了。"
    assert is_already_chinese(zh_in) is True
    r_zh = tr.translate(zh_in)
    assert r_zh.zh == zh_in
    assert r_zh.provider == "passthrough_zh"
    assert r_zh.error is None

    # Pure numbers, timestamps, units, URLs, symbols (EDGE-02)
    for passthrough_input in (
        "2026-12-24 1080p @ 60fps — $49.99 (100%)",
        "3.14159",
        "https://github.com/vvvvv-droid/clip-atlas",
        "12:34:56 -> 12:35:00",
        "v0.3.0 — 16GB / 60Hz",
    ):
        assert is_non_translatable_passthrough(passthrough_input) is True
        r_num = tr.translate(passthrough_input)
        assert r_num.zh == passthrough_input
        assert r_num.provider == "passthrough_symbol"
        assert r_num.error is None

    assert calls == []
    tr.close()


# ---------------------------------------------------------------------------
# 2. ASR Filler Cleanup, Glossary Singular/Plural/Keep-EN & Subtitle Typography
# ---------------------------------------------------------------------------


def test_asr_filler_cleanup_glossary_variants_and_subtitle_typography() -> None:
    # 1-arg normalize_zh_subtitle defaults to "standard" (backward compatible)
    assert (
        normalize_zh_subtitle("堆叠数十层Transformer模块后，原始文本转化为语义表征。")
        == "堆叠数十层 Transformer 模块后，原始文本转化为语义表征。"
    )
    # "clean" Netflix subtitle mode strips trailing 。/，/； while keeping ？/！/……
    assert normalize_zh_subtitle("这是一个测试句子。", punctuation="clean") == "这是一个测试句子"
    assert normalize_zh_subtitle("这是一个测试句子，", punctuation="clean") == "这是一个测试句子"
    assert normalize_zh_subtitle("真的假的？", punctuation="clean") == "真的假的？"
    assert normalize_zh_subtitle("太棒了！", punctuation="clean") == "太棒了！"
    assert normalize_zh_subtitle("让我想想……", punctuation="clean") == "让我想想……"

    # clean_asr_english collapses stutters & strips hesitation while keeping discourse markers
    assert clean_asr_english("um, uh, Honestly, the the model actually works.") == (
        "Honestly, the model actually works."
    )
    assert clean_asr_english("you don't even have to like") == "you don't even have to"
    assert clean_asr_english("um, uh, like, you know, basically, like, yeah...") == "yeah..."

    # Pure filler utterance returns crisp "嗯……" with 0 HTTP calls
    def _forbid_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        raise AssertionError("Pure filler should not hit HTTP")

    tr_filler = SubtitleTranslator(
        TranslatorConfig(mode="free", asr_filler_cleanup=True),
        http_opener=_forbid_opener,
    )
    r_f = tr_filler.translate("um, uh, like, you know, basically, like, yeah...")
    assert r_f.zh == "嗯……"
    assert r_f.provider == "filler_clean"
    tr_filler.close()

    # Singular/plural case-aware glossary & NMT alias repair
    pairs = parse_glossary(DEFAULT_TECH_GLOSSARY)
    assert (
        apply_glossary_postprocess(
            "Running 80 tokens per second",
            "以每秒 80 个令牌运行",
            pairs,
            apply_nmt_aliases=True,
        )
        == "以每秒 80 个词元运行"
    )
    assert (
        apply_glossary_postprocess(
            "lecture on tokenizers",
            "关于标记器的讲座",
            pairs,
            apply_nmt_aliases=True,
        )
        == "关于分词器的讲座"
    )
    assert (
        apply_glossary_postprocess(
            "The gradient flows through layers",
            "渐变流经各层",
            pairs,
            apply_nmt_aliases=True,
        )
        == "梯度流经各层"
    )
    assert (
        normalize_zh_subtitle(
            apply_glossary_postprocess(
                "zero-copy buffer on consumer GPUs",
                "在消费类 GPU 上的零复制缓冲区",
                pairs,
                apply_nmt_aliases=True,
            )
        )
        == "在消费级显卡上的零拷贝缓冲区"
    )

    # Budgeted Whisper initial_prompt glossary injection (<= 120 chars for glossary terms)
    prompt = build_whisper_prompt(
        "Previous sentence.",
        glossary="token=词元\nTransformer=Transformer\nQLoRA=QLoRA\nKV cache=KV 缓存",
    )
    assert prompt is not None
    assert "Transformer" in prompt and "QLoRA" in prompt and "Previous sentence." in prompt


# ---------------------------------------------------------------------------
# 3. Structured XML, Style Profiles, HY-MT1.5 / Qwen-MT / Qwen3 & Localhost Hygiene
# ---------------------------------------------------------------------------


def test_adapters_hymt_qwen_mt_ollama_qwen3_and_localhost_no_key_leak() -> None:
    captured: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def _opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        headers = {k.lower(): v for k, v in req.header_items()}
        body = json.loads((req.data or b"{}").decode("utf-8"))
        captured.append((req.full_url, headers, body))
        if req.full_url.endswith("/api/chat"):
            return 200, json.dumps({"message": {"content": "本地千问口语译文"}}).encode("utf-8")
        return 200, json.dumps({"choices": [{"message": {"content": "模型专精地道译文"}}]}).encode(
            "utf-8"
        )

    # A) Tencent HY-MT1.5 native template on localhost (NO API key required & NO cloud key leaked!)
    assert is_localhost_url("http://127.0.0.1:18181/v1") is True
    assert is_localhost_url("http://localhost:1234/v1") is True
    assert is_localhost_url("https://api.deepseek.com/v1") is False

    tr_hymt = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="http://127.0.0.1:18181/v1",
            api_key=SECRET_KEY,  # Saved cloud key MUST NOT be sent to localhost!
            api_model="HY-MT1.5-1.8B",
            glossary="KV cache=KV 缓存",
        ),
        http_opener=_opener,
    )
    r_hy = tr_hymt.translate("Once your KV cache overflows, throughput drops.", bypass_cache=True)
    assert r_hy.zh == "模型专精地道译文"
    _url, hdrs, body = captured[-1]
    assert "authorization" not in hdrs, f"Cloud API key leaked to localhost headers: {hdrs}"
    assert len(body["messages"]) == 1
    assert "翻译" in body["messages"][0]["content"]
    assert "KV cache 翻译成 KV 缓存" in body["messages"][0]["content"]
    tr_hymt.close()

    # B) DashScope Qwen-MT native translation_options adapter
    tr_qmt = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
            api_key=SECRET_KEY,
            api_model="qwen-mt-flash",
            style="tech_podcast",
            glossary="zero-copy=零拷贝",
        ),
        http_opener=_opener,
    )
    r_qmt = tr_qmt.translate("Zero-copy buffers cut latency.", bypass_cache=True)
    assert r_qmt.zh == "模型专精地道译文"
    _url, hdrs, body = captured[-1]
    assert hdrs.get("authorization") == f"Bearer {SECRET_KEY}"
    assert "translation_options" in body
    assert body["translation_options"]["source_lang"] == "English"
    assert body["translation_options"]["target_lang"] == "Chinese"
    assert body["translation_options"]["terms"] == [{"source": "zero-copy", "target": "零拷贝"}]
    assert "temperature" not in body
    tr_qmt.close()

    # C) Ollama Qwen3 enforces think=False to prevent reasoning token stalls
    tr_ol = SubtitleTranslator(
        TranslatorConfig(
            mode="ollama",
            ollama_base="http://127.0.0.1:11434",
            ollama_model="qwen3:4b",
            style="concise",
        ),
        http_opener=_opener,
    )
    r_ol = tr_ol.translate("At the end of the day, speed matters.", bypass_cache=True)
    assert r_ol.zh == "本地千问口语译文"
    _url, _hdrs, body = captured[-1]
    assert body.get("think") is False
    assert body["messages"][0]["role"] == "system"
    assert "极简快读" in body["messages"][0]["content"]
    tr_ol.close()


# ---------------------------------------------------------------------------
# 4. Adversarial & Malformed LLM Outputs, Circuit Breaker & Zero-Blank Fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_reply,expected",
    [
        ("<think>Thinking about idioms...</think>说白了这事儿稳了", "说白了这事儿稳了"),
        ("```markdown\n说白了这事儿稳了\n```", "说白了这事儿稳了"),
        ("好的，以下是简体中文译文：\n说白了这事儿稳了", "说白了这事儿稳了"),
        ("译文：「说白了这事儿稳了」（注：口语意译）", "说白了这事儿稳了"),
        ("<translation>说白了这事儿稳了</translation>", "说白了这事儿稳了"),
    ],
)
def test_llm_output_sanitizer_strips_think_fences_preambles_and_notes(
    raw_reply: str, expected: str
) -> None:
    def _mock_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if req.full_url.endswith("/chat/completions"):
            return 200, json.dumps({"choices": [{"message": {"content": raw_reply}}]}).encode(
                "utf-8"
            )
        return 500, b"{}"

    tr = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="https://api.example.com/v1",
            api_key=SECRET_KEY,
            api_model="deepseek-chat",
            fallback_to_free=True,
        ),
        http_opener=_mock_opener,
    )
    res = tr.translate("Honestly, we can pull this off easily.", bypass_cache=True)
    assert res.provider == "openai"
    assert res.fallback_used is False
    assert res.zh == expected
    tr.close()


@pytest.mark.parametrize(
    "bad_body",
    [
        b"not valid json {{{",
        b"\xff\xfe\xfd truncated invalid utf8",
        json.dumps({"choices": [{"message": {"content": None}}]}).encode("utf-8"),
        json.dumps({"choices": [{"message": {"content": ["list-not-str"]}}]}).encode("utf-8"),
        json.dumps(
            {"choices": [{"message": {"content": "<think>unclosed thinking without output"}}]}
        ).encode("utf-8"),
        json.dumps(
            {"choices": [{"message": {"content": "Honestly, we can pull this off easily."}}]}
        ).encode("utf-8"),  # EN echo
        json.dumps({"choices": [{"message": {"content": "哈哈哈哈" * 40}}]}).encode(
            "utf-8"
        ),  # repetition loop
        json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": "这是一个非常非常长而且严重偏离原文长度限制的胡言乱语扩展输出"
                            * 6
                        }
                    }
                ]
            }
        ).encode("utf-8"),  # >2.2x runaway explosion
        json.dumps(
            {"choices": [{"message": {"content": "<context>leaked prompt tag</context>译文"}}]}
        ).encode("utf-8"),  # prompt tag leak
    ],
)
def test_adversarial_llm_outputs_trigger_zero_blank_free_fallback(bad_body: bytes) -> None:
    def _mock_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if req.full_url.endswith("/chat/completions"):
            return 200, bad_body
        payload = [[["免配置兜底译文成功", "x"]], None, "en"]
        return 200, json.dumps(payload).encode("utf-8")

    tr = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="https://api.example.com/v1",
            api_key=SECRET_KEY,
            api_model="deepseek-chat",
            fallback_to_free=True,
        ),
        http_opener=_mock_opener,
    )
    res = tr.translate("Honestly, we can pull this off easily.", bypass_cache=True)
    assert res.zh == "免配置兜底译文成功"
    assert res.provider == "free_fallback"
    assert res.fallback_used is True
    tr.close()


def test_llm_circuit_breaker_trips_even_with_bypass_cache_and_redacts_secrets() -> None:
    llm_hits = {"n": 0}
    free_hits = {"n": 0}

    def _failing_llm_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if req.full_url.endswith("/chat/completions"):
            llm_hits["n"] += 1
            raise RuntimeError(f"HTTP 429 rate limited for key {SECRET_KEY}")
        free_hits["n"] += 1
        payload = [[["熔断兜底译文", "x"]], None, "en"]
        return 200, json.dumps(payload).encode("utf-8")

    tr = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="https://api.example.com/v1",
            api_key=SECRET_KEY,
            api_model="deepseek-chat",
            fallback_to_free=True,
        ),
        http_opener=_failing_llm_opener,
    )
    r1 = tr.translate("First failing call.", bypass_cache=True)
    r2 = tr.translate("Second failing call trips breaker.", bypass_cache=True)
    # Third call with bypass_cache=True MUST still honor the open circuit breaker!
    r3 = tr.translate("Third call skips tripped circuit.", bypass_cache=True)
    assert r1.zh == "熔断兜底译文" and r1.fallback_used is True
    assert r2.zh == "熔断兜底译文" and r2.fallback_used is True
    assert r3.zh == "熔断兜底译文" and r3.fallback_used is True
    assert llm_hits["n"] == 2
    assert free_hits["n"] == 3
    assert SECRET_KEY not in (tr.last_error or "")
    assert SECRET_KEY not in (r1.error or "")

    # test_connection explicitly retries past the open circuit breaker
    probe = tr.test_connection(sample_text="Retry probe.")
    assert probe["ok"] is False
    assert llm_hits["n"] == 3
    assert SECRET_KEY not in probe["error"]
    tr.close()


# ---------------------------------------------------------------------------
# 5. Context-Fingerprinted Bounded LRU Cache & Structured XML Context Window
# ---------------------------------------------------------------------------


def test_context_fingerprinted_bounded_lru_cache_and_xml_context() -> None:
    sent_payloads: list[dict[str, Any]] = []

    def _opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        body = json.loads((req.data or b"{}").decode("utf-8"))
        sent_payloads.append(body)
        user_msg = body["messages"][-1]["content"]
        if "Andrej" in user_msg:
            reply = "这期视频太炸裂了"
        elif "kernel" in user_msg:
            reply = "这个内核改动太厉害了"
        else:
            reply = "非常出色的技术实现"
        return 200, json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")

    tr = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="https://api.example.com/v1",
            api_key=SECRET_KEY,
            api_model="deepseek-chat",
            style="colloquial",
            context_window=5,
        ),
        cache_size=24,
        http_opener=_opener,
    )

    tr.translate("Andrej dropped a new lecture on tokenizers.")
    r_ctx1 = tr.translate("That's huge.")
    assert r_ctx1.cached is False
    assert r_ctx1.zh == "这期视频太炸裂了"

    # Structured XML framing: exactly 2 messages (system + user), NO fake chat-turn replay!
    assert len(sent_payloads[-1]["messages"]) == 2
    assert "<context>" in sent_payloads[-1]["messages"][-1]["content"]
    assert "<current>That's huge.</current>" in sent_payloads[-1]["messages"][-1]["content"]

    # Switch topic -> short cue ("That's huge.") must NOT return stale cache from Andrej topic!
    tr.clear_context()
    tr.translate("We patched the Linux kernel zero-copy buffer.")
    r_ctx2 = tr.translate("That's huge.")
    assert r_ctx2.cached is False
    assert r_ctx2.zh == "这个内核改动太厉害了"

    # Strictly bounded LRU cache & context window
    for idx in range(40):
        tr.translate(f"Unique long technical sentence number {idx} for LRU eviction bounds test.")
    assert len(tr._cache) <= 24
    assert len(tr._context) <= 8
    tr.close()


# ---------------------------------------------------------------------------
# 6. Fast-Mode Micro-Hold & Tier-2 Merge + Concurrency / Two-Pass / 10x Restart Stress
# ---------------------------------------------------------------------------


def test_fast_mode_sentence_aggregator_micro_hold_and_tier2_merge() -> None:
    assert is_hard_dangling_clause("Wait so the reason this actually works is because the") is True
    assert is_hard_dangling_clause("Large language models predict the next token.") is False

    # Hard dangling clause in fast mode micro-holds and stitches cleanly!
    agg = SentenceAggregator()
    a1 = agg.push_final(
        0,
        2200,
        "Wait so the reason this actually works is because the",
        allow_pending_hold=False,
    )
    assert len(a1) == 1 and a1[0].kind == "hold"
    a2 = agg.push_final(
        2300,
        4600,
        "gradient just flows straight through cleanly.",
        allow_pending_hold=False,
    )
    assert len(a2) == 1 and a2[0].kind == "emit_new" and a2[0].merged is True
    assert "because the gradient just flows" in a2[0].en

    # Micro-hold flushes promptly after 0.9s timeout (never stalls!)
    agg.reset()
    t0 = 100.0
    agg.push_final(0, 1200, "Because the model is", allow_pending_hold=False, now_mono=t0)
    assert agg.flush_if_stale(silent_seconds=0.2, now_mono=t0 + 0.3) is None
    flushed = agg.flush_if_stale(silent_seconds=0.2, now_mono=t0 + 1.0)
    assert flushed is not None and flushed.kind == "emit_new"

    # Tier-2 in-place merge works even in fast mode when prev clause was dangling!
    agg.reset()
    # > 14 words so it skips micro-hold and emits, then gets completed within 1.6s
    long_dangling = "Imagine you happen across a very detailed short movie script that describes a scene between"
    r1 = agg.push_final(0, 2600, long_dangling, allow_pending_hold=False)
    assert len(r1) == 1 and r1[0].kind == "emit_new"
    agg.record_emitted(seg_id=5, start_ms=0, end_ms=2600, en=r1[0].en)
    r2 = agg.push_final(2900, 4400, "a person and their AI assistant.", allow_pending_hold=False)
    assert len(r2) == 1 and r2[0].kind == "merge_existing" and r2[0].target_seg_id == 5
    assert "scene between a person and their AI assistant." in r2[0].en


def test_two_pass_refinement_ordering_edit_immutability_and_10x_restart_stress(
    tmp_path: Path,
) -> None:
    store = SettingsStore(data_dir=tmp_path)
    store.update(
        {
            "translator_mode": "openai",
            "api_base": "https://api.example.com/v1",
            "api_key": SECRET_KEY,
            "api_model": "deepseek-chat",
            "two_pass_refine": True,
            "subtitle_mode": "steady",
        }
    )
    broadcaster = SSEBroadcaster()
    sub_q = broadcaster.subscribe()

    refine_gate = threading.Event()
    refine_order: list[str] = []

    def _opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if "translate.googleapis.com" in req.full_url or "clients5.google.com" in req.full_url:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query).get("q", [""])[0]
            # Deliberately delay seg #1 longer than seg #2 to test Pass-1 out-of-order arrival!
            if "First complete" in q:
                time.sleep(0.18)
                payload = [[["一阶段首句初译", q]], None, "en"]
            else:
                time.sleep(0.02)
                payload = [[["一阶段次句初译", q]], None, "en"]
            return 200, json.dumps(payload).encode("utf-8")
        if req.full_url.endswith("/chat/completions"):
            refine_gate.wait(timeout=3.0)
            body = json.loads((req.data or b"{}").decode("utf-8"))
            user_prompt = body["messages"][-1]["content"]
            refine_order.append(user_prompt)
            if "<current>First complete" in user_prompt:
                reply = "二阶段精修第一句"
            else:
                reply = "二阶段精修第二句"
            return 200, json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")
        return 404, b"{}"

    asr_lines = [
        "First complete sentence about neural networks.",
        "Second complete sentence about attention heads.",
    ]
    idx_box = {"i": 0}

    class _StubModel:
        def transcribe(
            self, audio: np.ndarray, **kwargs: Any
        ) -> tuple[list[_FakeWhisperSeg], dict]:
            if audio.size <= 3200:
                return [], {}
            i = min(idx_box["i"], len(asr_lines) - 1)
            idx_box["i"] += 1
            return [_FakeWhisperSeg(asr_lines[i])], {}

    asr = FasterWhisperASR(
        model_name="tiny.en",
        device_mode="cpu",
        cache_dir=tmp_path / "models",
        model_factory=lambda *a, **kw: _StubModel(),
    )
    tr = SubtitleTranslator(store.get().to_translator_config(), http_opener=_opener)
    ctrl = LivePipelineController(
        settings_store=store, broadcaster=broadcaster, asr_engine=asr, translator=tr
    )

    ctrl._session_token = 1
    ctrl._running = True
    t_ref = threading.Thread(target=ctrl._refine_worker_loop, args=(1,), daemon=True)
    t_tr = threading.Thread(target=ctrl._translate_worker_loop, args=(1,), daemon=True)
    t_asr = threading.Thread(target=ctrl._asr_worker_loop, args=(1,), daemon=True)
    ctrl._refine_thread = t_ref
    ctrl._translate_thread = t_tr
    ctrl._asr_thread = t_asr
    t_ref.start()
    t_tr.start()
    t_asr.start()

    sample = np.full(16000, 0.2, dtype=np.float32)
    ctrl._asr_queue.put(AudioSegment(audio=sample, start_ms=0, end_ms=2000, is_final=True))
    ctrl._asr_queue.put(AudioSegment(audio=sample, start_ms=2200, end_ms=4200, is_final=True))

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and len(ctrl.get_history()["segments"]) < 2:
        time.sleep(0.03)
    # Wait for Pass-1 on both segments so user edit tests Pass-2 immutability
    deadline2 = time.monotonic() + 5.0
    while time.monotonic() < deadline2:
        segs_now = ctrl.get_history()["segments"]
        if len(segs_now) == 2 and all(s["zh"] for s in segs_now):
            break
        time.sleep(0.03)

    # User edits segment #1 BEFORE Pass-2 completes -> Pass-2 MUST NOT overwrite!
    ctrl.edit_segment(1, zh="用户手动精校译文绝不可被覆盖")
    refine_gate.set()
    ctrl._asr_queue.put(_EOFMarker(session_token=1))
    t_asr.join(timeout=6.0)
    t_tr.join(timeout=6.0)
    t_ref.join(timeout=6.0)

    segs = ctrl.get_history()["segments"]
    assert len(segs) == 2
    assert segs[0]["zh"] == "用户手动精校译文绝不可被覆盖"
    assert segs[0]["edited"] is True
    assert segs[1]["zh"] == "二阶段精修第二句"
    assert segs[1]["refined"] is True
    assert segs[1]["translation_provider"] == "openai"

    # Verify ordered context: segment #2's Pass-2 prompt saw segment #1 in <context>!
    assert any(
        "First complete sentence" in p and "Second complete sentence" in p for p in refine_order
    )

    # Verify SSE emitted subtitle_update with refined=True
    events: list[dict[str, Any]] = []
    while not sub_q.empty():
        ev = sub_q.get_nowait()
        if ev is not None:
            events.append(ev)
    assert any(
        e.get("type") == "subtitle_update" and e.get("id") == 2 and e.get("refined") is True
        for e in events
    )

    # 10x rapid start/stop/clear stress test (zero deadlocks, clean shutdown)
    for _ in range(10):
        ctrl.start(source_mode="mock", mock_interval_ms=50)
        time.sleep(0.03)
        ctrl.clear()
        ctrl.stop()
    assert ctrl.is_running is False
    ctrl.close()


# ---------------------------------------------------------------------------
# 7. Local Server Auto-Detection & Managed LocalMTManager Lifecycle
# ---------------------------------------------------------------------------


def test_detect_local_servers_live_mock_and_local_mt_manager_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Spin up an ephemeral local OpenAI-compatible mock server and verify <300ms probe parses it
    class _FakeLocalHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            body = json.dumps({"data": [{"id": "HY-MT1.5-1.8B"}, {"id": "qwen3:4b"}]}).encode(
                "utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeLocalHandler)
    port = int(httpd.server_address[1])
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        import backend.local_mt as lmt_mod

        monkeypatch.setattr(lmt_mod, "DEFAULT_LOCAL_MT_PORT", port)
        t0 = time.monotonic()
        res = detect_local_servers(timeout_s=0.20)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert res["ok"] is True
        assert elapsed_ms < 800.0
        matched = [s for s in res["servers"] if f":{port}/" in s["base_url"]]
        assert len(matched) == 1
        assert matched[0]["recommended_model"] == "HY-MT1.5-1.8B"
        assert "qwen3:4b" in matched[0]["models"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2.0)

    # LocalMTManager offline install extraction + stop emits BOTH task & target == "local_mt"
    broadcaster = SSEBroadcaster()
    sub_q = broadcaster.subscribe()
    mgr = LocalMTManager(data_dir=tmp_path / "mt_data", broadcaster=broadcaster, port=18999)
    st0 = mgr.get_status()
    assert st0["installed"] is False and st0["running"] is False

    # Prepare synthetic server zip + gguf file (offline extraction test, no real spawn)
    fake_zip = tmp_path / "llama_vulkan.zip"
    with zipfile.ZipFile(fake_zip, "w") as zf:
        zf.writestr("bin/llama-server.exe", b"MZ-fake-exe")
        zf.writestr("bin/ggml-vulkan.dll", b"MZ-fake-dll")
        zf.writestr("bin/README.txt", b"ignored")
    mgr._extract_server_zip(fake_zip)
    assert (mgr.server_dir / "llama-server.exe").is_file()
    assert (mgr.server_dir / "ggml-vulkan.dll").is_file()
    assert not (mgr.server_dir / "README.txt").exists()

    stop_res = mgr.stop()
    assert stop_res["ok"] is True
    evts = []
    while not sub_q.empty():
        ev = sub_q.get_nowait()
        if ev is not None:
            evts.append(ev)
    assert any(
        e.get("type") == "runtime_progress"
        and e.get("task") == "local_mt"
        and e.get("target") == "local_mt"
        for e in evts
    )


# ---------------------------------------------------------------------------
# 8. Full v2 REST API Contract (Presets, Test Aliases, Detect-Local, Local-MT, Retranslate)
# ---------------------------------------------------------------------------


def test_v2_rest_endpoints_aliases_settings_and_batch_retranslate(tmp_path: Path) -> None:
    ui_dir = tmp_path / "ui"
    ui_dir.mkdir()
    (ui_dir / "index.html").write_text("<!doctype html><title>Studio</title>", encoding="utf-8")
    (ui_dir / "overlay.html").write_text("<!doctype html><title>Overlay</title>", encoding="utf-8")

    retranslate_prompts: list[str] = []

    def _stub_http(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if req.full_url.endswith("/chat/completions"):
            body = json.loads((req.data or b"{}").decode("utf-8"))
            retranslate_prompts.append(body["messages"][-1]["content"])
            return 200, json.dumps(
                {"choices": [{"message": {"content": "地道口语精修译文"}}]}
            ).encode("utf-8")
        payload = [[["免配置测试译文", "x"]], None, "en"]
        return 200, json.dumps(payload).encode("utf-8")

    stub_asr = FasterWhisperASR(
        model_name="tiny.en",
        device_mode="cpu",
        cache_dir=tmp_path / "models",
        model_factory=lambda *a, **kw: type(
            "M", (), {"transcribe": lambda self, *a, **kw: ([], {})}
        )(),
    )
    stub_tr = SubtitleTranslator(TranslatorConfig(mode="free"), http_opener=_stub_http)
    srv = create_server(
        host="127.0.0.1",
        port=0,
        ui_dir=ui_dir,
        data_dir=tmp_path / "data",
        output_dir=tmp_path / "out",
        asr_engine=stub_asr,
        translator=stub_tr,
    )
    srv.start_in_thread()
    base = srv.base_url
    try:
        # 1) GET /api/translator/presets -> all 12 contract presets + 4 styles
        code, presets = _http_json(base, "GET", "/api/translator/presets")
        assert code == 200 and presets["ok"] is True
        preset_ids = {p["id"] for p in presets["presets"]}
        for required_id in (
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
            assert required_id in preset_ids, f"Missing preset: {required_id}"
        style_ids = {s["id"] for s in presets["styles"]}
        assert {"colloquial", "tech_podcast", "academic", "concise"}.issubset(style_ids)

        # 2) Additive Settings persistence, clamping & alias support (api_base_url / model)
        code, saved = _http_json(
            base,
            "POST",
            "/api/settings",
            {
                "translation_style": "tech_podcast",
                "translation_context_window": 99,  # clamps to 8
                "two_pass_refine": False,
                "fallback_to_free": True,
                "subtitle_punctuation": "standard",
                "asr_filler_cleanup": False,
                "api_base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "api_key": SECRET_KEY,
            },
        )
        assert code == 200
        assert saved["translation_style"] == "tech_podcast"
        assert saved["translation_context_window"] == 8
        assert saved["two_pass_refine"] is False
        assert saved["fallback_to_free"] is True
        assert saved["subtitle_punctuation"] == "standard"
        assert saved["asr_filler_cleanup"] is False
        assert saved["api_base"] == "https://api.deepseek.com/v1"
        assert saved["api_model"] == "deepseek-chat"
        assert saved["api_key"] == "" and saved["api_key_set"] is True
        assert SECRET_KEY not in json.dumps(saved)

        # 3) POST /api/translator/test supports BOTH new and legacy aliases + returns BOTH latency_ms & elapsed_ms
        code, probe = _http_json(
            base,
            "POST",
            "/api/translator/test",
            {
                "translator_mode": "openai",
                "api_base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "translation_style": "colloquial",
                "subtitle_punctuation": "clean",
                "sample_text": "Honestly, that demo blew everyone away.",
            },
        )
        assert code == 200 and probe["ok"] is True
        assert probe["zh"] == "地道口语精修译文"
        assert probe["en"] == "Honestly, that demo blew everyone away."
        assert "latency_ms" in probe and "elapsed_ms" in probe
        assert probe["fallback_used"] is False
        assert SECRET_KEY not in json.dumps(probe)

        # 4) GET /api/translator/detect-local & /api/translator/local-mt/{status,stop}
        code, local_res = _http_json(base, "GET", "/api/translator/detect-local")
        assert code == 200 and local_res["ok"] is True
        assert isinstance(local_res["servers"], list)
        assert "managed_local_mt" in local_res

        code, mt_st = _http_json(base, "GET", "/api/translator/local-mt/status")
        assert code == 200 and mt_st["ok"] is True
        for key in (
            "installed",
            "running",
            "downloading",
            "progress",
            "stage",
            "base_url",
            "model_id",
        ):
            assert key in mt_st

        code, mt_stop = _http_json(base, "POST", "/api/translator/local-mt/stop", {})
        assert code == 200 and mt_stop["ok"] is True

        # 5) POST /api/live/retranslate: ordered sliding-window polish, skips edited cues, emits SSE subtitle_update
        _http_json(
            base,
            "POST",
            "/api/settings",
            {"translator_mode": "openai", "subtitle_punctuation": "clean"},
        )
        _http_json(base, "POST", "/api/live/start", {"source_mode": "mock", "mock_interval_ms": 50})
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            _, hist = _http_json(base, "GET", "/api/live/history")
            if not hist["running"] and len(hist["segments"]) >= 4:
                break
            time.sleep(0.05)

        _http_json(base, "POST", "/api/live/edit", {"id": 2, "zh": "手动校对句子绝不覆盖"})

        sse_evts: list[dict[str, Any]] = []
        stop_evt = threading.Event()

        def _sse_reader() -> None:
            conn = http.client.HTTPConnection(srv.host, srv.port, timeout=6)
            conn.request("GET", "/api/live/stream")
            resp = conn.getresponse()
            try:
                while not stop_evt.is_set():
                    line = resp.readline()
                    if not line:
                        break
                    txt = line.decode("utf-8", errors="replace").strip()
                    if txt.startswith("data: "):
                        ev = json.loads(txt[6:])
                        sse_evts.append(ev)
                        if len([e for e in sse_evts if e.get("type") == "subtitle_update"]) >= 3:
                            break
            finally:
                conn.close()

        reader = threading.Thread(target=_sse_reader, daemon=True)
        reader.start()
        time.sleep(0.1)

        retranslate_prompts.clear()
        code, ret = _http_json(base, "POST", "/api/live/retranslate", {})
        stop_evt.set()
        reader.join(timeout=2.0)

        assert code == 200 and ret["ok"] is True
        assert ret["skipped_edited"] == 1
        assert ret["updated"] == 3
        assert ret["total"] == 4
        # Segment #3 prompt should have received <context> AND <next_hint>!
        assert any("<context>" in p and "<next_hint>" in p for p in retranslate_prompts)
        assert any(
            e.get("type") == "subtitle_update" and e.get("refined") is True for e in sse_evts
        )

        _, hist_after = _http_json(base, "GET", "/api/live/history")
        by_id = {s["id"]: s for s in hist_after["segments"]}
        assert by_id[2]["zh"] == "手动校对句子绝不覆盖"
        assert by_id[2]["edited"] is True
        assert by_id[1]["zh"] == "地道口语精修译文"
        assert by_id[1]["refined"] is True
    finally:
        srv.shutdown()
