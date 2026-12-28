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


# ---------------------------------------------------------------------------
# 9. Phase-2 Regression & Mutant-Killer Suite (Translator + LocalMT)
# ---------------------------------------------------------------------------


def test_circuit_breaker_no_infinite_lockout_and_half_open_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.translator as tr_mod

    clock = [100.0]
    monkeypatch.setattr(tr_mod.time, "monotonic", lambda: clock[0])

    llm_hits = {"n": 0}
    should_fail = {"v": True}

    def _opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if req.full_url.endswith("/chat/completions"):
            llm_hits["n"] += 1
            if should_fail["v"]:
                raise RuntimeError("HTTP 503 upstream overloaded")
            return 200, json.dumps(
                {"choices": [{"message": {"content": "恢复后的地道译文"}}]}
            ).encode("utf-8")
        return 200, json.dumps([[["免费兜底译文", "x"]], None, "en"]).encode("utf-8")

    cfg = TranslatorConfig(
        mode="openai",
        api_base="https://api.example.com/v1",
        api_key=SECRET_KEY,
        api_model="deepseek-chat",
        fallback_to_free=True,
    )
    tr = SubtitleTranslator(cfg, http_opener=_opener)
    cb_key = tr._provider_cb_key("openai", cfg)

    # 2 failures at t=100, t=101 trip the breaker until t=131.0
    tr.translate("Line one fails.", bypass_cache=True)
    clock[0] = 101.0
    tr.translate("Line two trips breaker.", bypass_cache=True)
    assert llm_hits["n"] == 2
    assert tr._cb_state[cb_key] == (2, 131.0)

    # Repeated translate() & refine_with_context() during cooldown MUST NOT extend until past 131.0!
    for t_now in (110.0, 120.0, 129.0):
        clock[0] = t_now
        r_cd = tr.translate(f"During cooldown {t_now}.", bypass_cache=True)
        assert r_cd.fallback_used is True
        assert r_cd.zh == "免费兜底译文"
        assert tr._cb_state[cb_key] == (2, 131.0)
        assert tr.last_error  # fallback_used preserves primary error

    clock[0] = 129.5
    r_ref = tr.refine_with_context("During cooldown refine.", "已有初稿")
    assert r_ref.refined is False and r_ref.error is not None
    assert llm_hits["n"] == 2
    assert tr._cb_state[cb_key] == (2, 131.0)

    # Past 30s cooldown (t=131.5): breaker resets fails to 0 (NOT 1!) and probes again
    clock[0] = 131.5
    tr.translate("Single failure after cooldown.", bypass_cache=True)
    assert llm_hits["n"] == 3
    assert tr._cb_is_open(cb_key) is False
    assert tr._cb_state[cb_key][0] == 1

    # Second consecutive failure re-trips until t=162.0
    clock[0] = 132.0
    tr.translate("Second failure re-trips.", bypass_cache=True)
    assert llm_hits["n"] == 4
    assert tr._cb_is_open(cb_key) is True

    # Past second cooldown: LLM succeeds -> full recovery and clears last_error
    clock[0] = 165.0
    should_fail["v"] = False
    r_ok = tr.translate("Recovered cleanly.", bypass_cache=True)
    assert llm_hits["n"] == 5
    assert r_ok.provider == "openai" and r_ok.fallback_used is False
    assert r_ok.zh == "恢复后的地道译文"
    assert tr.last_error == ""
    tr.close()


def test_glossary_ordering_backslash_safety_nmt_protection_and_destiffen() -> None:
    import backend.translator as tr_mod

    # 1) "tokenizer" alias ("令牌器"/"标记器") repaired BEFORE "token" ("令牌"/"标记")!
    pairs = parse_glossary(DEFAULT_TECH_GLOSSARY)
    assert (
        apply_glossary_postprocess(
            "The token goes through the tokenizer.",
            "令牌通过令牌器处理。",
            pairs,
            apply_nmt_aliases=True,
        )
        == "词元通过分词器处理。"
    )
    assert (
        apply_glossary_postprocess(
            "A token and tokenizer work together.",
            "一个标记和标记器一起工作。",
            pairs,
            apply_nmt_aliases=True,
        )
        == "一个词元和分词器一起工作。"
    )

    # 2) Longest-first user glossary & backslash-safe replacement (zero re.error crash!)
    assert (
        apply_glossary_postprocess(
            "Use token bucket for each token.",
            "用 token bucket 控制 token。",
            [("token", "词元"), ("token bucket", "令牌桶")],
        )
        == "用 令牌桶 控制 词元。"
    )
    assert (
        apply_glossary_postprocess(
            "Keep token path",
            "保留 token 路径",
            [("token", r"C:\1\g<0>")],
        )
        == r"保留 C:\1\g<0> 路径"
    )
    # Terms ending with 's' do not add spurious 'es' suffix; EN-gating skips absent terms
    assert apply_glossary_postprocess("process", "process", [("process", "进程")]) == "进程"
    assert (
        apply_glossary_postprocess("processes", "processes", [("process", "进程")]) == "processes"
    )
    assert apply_glossary_postprocess("unrelated sentence", "token", [("token", "词元")]) == "token"
    assert apply_glossary_postprocess("", "保留原译文", [("token", "词元")]) == "保留原译文"

    # AI vs "Artificial Intelligence" gating
    assert (
        apply_glossary_postprocess(
            "Artificial intelligence changes everything.",
            "人工智能改变一切。",
            [],
            apply_nmt_aliases=True,
        )
        == "人工智能改变一切。"
    )
    assert (
        apply_glossary_postprocess(
            "AI changes everything.",
            "人工智能改变一切。",
            [],
            apply_nmt_aliases=True,
        )
        == "AI改变一切。"
    )

    # format_glossary_text & parse_glossary dict/tuple variants
    assert (
        tr_mod.format_glossary_text([("token", "词元"), ("GPU", "显卡")]) == "token=词元\nGPU=显卡"
    )
    parsed_multi = parse_glossary(
        [{"src": "kv", "dst": "键值"}, {"source": "llm", "target": "大模型"}, ("api", "接口")]
    )
    assert parsed_multi == [("kv", "键值"), ("llm", "大模型"), ("api", "接口")]

    # _protect_terms_for_nmt longest-first + _restore_protected_terms space & backslash tolerant
    protected, restores = tr_mod._protect_terms_for_nmt(
        "PyTorch Lightning gradient flows through layers on consumer GPU VRAM",
        [
            ("PyTorch", "PyTorch"),
            ("PyTorch Lightning", "PyTorch Lightning"),
            ("UnusedTerm", "UnusedTerm"),
        ],
        "colloquial",
    )
    assert "PyTorch Lightning" not in protected
    assert any(dst == "PyTorch Lightning" for _, dst in restores)
    assert not any(dst == "UnusedTerm" for _, dst in restores)
    spaced_zh = protected.replace("ZXQTERM0ZXQ", "ZXQTERM 0 ZXQ")
    restored = tr_mod._restore_protected_terms(spaced_zh, restores)
    assert (
        "PyTorch Lightning" in restored
        and "显存" in restored
        and "梯度" in restored
        and "消费级显卡" in restored
    )
    assert (
        tr_mod._restore_protected_terms("路径 ZXQTERM 0 ZXQ", [("ZXQTERM0ZXQ", r"C:\1")])
        == r"路径 C:\1"
    )

    # _destiffen_zh_subtitle style & movie-script context gating
    assert (
        tr_mod._destiffen_zh_subtitle(
            "A movie script about an AI assistant", "您的该脚本已被撕断", "colloquial"
        )
        == "你的这份剧本被撕掉了"
    )
    assert (
        tr_mod._destiffen_zh_subtitle("A Python build script", "您的该脚本运行正常", "academic")
        == "您的这个脚本运行正常"
    )
    assert tr_mod._destiffen_zh_subtitle("hello", "pure ascii", "colloquial") == "pure ascii"


def test_sanitizer_validator_typography_guards_and_think_models() -> None:
    import backend.translator as tr_mod

    # Unopened </think>, <thought>, single-line & non-CJK fences, empty quotes, non-str
    assert (
        tr_mod._sanitize_llm_output("先分析语境再意译\n</think>\n说白了这事儿稳了")
        == "说白了这事儿稳了"
    )
    assert (
        tr_mod._sanitize_llm_output("<thought>internal reasoning</thought>最终译文") == "最终译文"
    )
    assert tr_mod._sanitize_llm_output("```说白了这事儿稳了```") == "说白了这事儿稳了"
    assert tr_mod._sanitize_llm_output("```text\nPyTorch GPU\n```") == "PyTorch GPU"
    assert tr_mod._sanitize_llm_output("```zh\n单行不闭合译文```") == "单行不闭合译文"
    assert tr_mod._sanitize_llm_output('""') == ""
    assert tr_mod._sanitize_llm_output("「」") == ""
    assert tr_mod._sanitize_llm_output("") == ""
    assert tr_mod._sanitize_llm_output(None) == ""  # type: ignore[arg-type]

    # Direct _validate_translation tests (empty, leak tags, exact length boundary)
    assert tr_mod._validate_translation("Hello world", "") == (False, "empty")
    for leaked in (
        "译文</draft_zh>",
        "<next_hint>Next line</next_hint>译文",
        "<think>漏出的思考",
        "思考</think>译文",
    ):
        ok, reason = tr_mod._validate_translation("Hello world", leaked)
        assert ok is False and reason.startswith("prompt_leak:")

    # Length boundary: en=20 chars -> max_len=48, len(en)+40=60; 60 distinct CJK ok, 61 explodes
    en20 = "a" * 20
    zh60 = "".join(chr(0x4E00 + i) for i in range(60))
    zh61 = "".join(chr(0x4E00 + i) for i in range(61))
    assert tr_mod._validate_translation(en20, zh60) == (True, "")
    assert tr_mod._validate_translation(en20, zh61) == (False, "length_explosion")

    # Punctuation collapse & fast guards
    assert normalize_zh_subtitle("测试,.", punctuation="standard") == "测试。"
    assert normalize_zh_subtitle("", punctuation="standard") == ""
    assert normalize_zh_subtitle("太棒了!!", punctuation="standard") == "太棒了！"
    assert normalize_zh_subtitle("太棒了！！", punctuation="standard") == "太棒了！"
    assert normalize_zh_subtitle("模型，，测试", punctuation="standard") == "模型，测试"

    assert is_already_chinese("We talk about 词元 and 词嵌入 today.") is False
    assert is_localhost_url("") is False
    assert is_non_translatable_passthrough("") is False
    assert clean_asr_english("这句已经是纯中文了。") == "这句已经是纯中文了。"
    assert clean_asr_english("1080p 60fps") == "1080p 60fps"
    assert TranslatorConfig().asr_filler_cleanup is True
    assert tr_mod.get_preset_by_id("deepseek")["needs_key"] is True  # type: ignore[index]
    assert tr_mod.get_preset_by_id("openai")["needs_key"] is True  # type: ignore[index]
    assert tr_mod.get_preset_by_id("free")["needs_key"] is False  # type: ignore[index]

    # _is_thinking_model positive & negative assertions
    assert tr_mod._is_thinking_model("qwen3:4b") is True
    assert tr_mod._is_thinking_model("deepseek-r1:7b") is True
    assert tr_mod._is_thinking_model("qwq-32b") is True
    assert tr_mod._is_thinking_model("gpt-4o-mini") is False
    assert tr_mod._is_thinking_model("deepseek-chat") is False

    # _validate_http_url & payload parsers
    with pytest.raises(ValueError):
        tr_mod._validate_http_url("ftp://example.com/v1")
    with pytest.raises(ValueError):
        tr_mod._validate_http_url("https://")
    with pytest.raises(ValueError):
        tr_mod._parse_google_gtx_payload(b"{}")
    with pytest.raises(ValueError):
        tr_mod._parse_mymemory_payload(b"[]")
    with pytest.raises(ValueError):
        tr_mod._parse_mymemory_payload(b"{}")
    with pytest.raises(ValueError):
        tr_mod._parse_mymemory_payload(
            json.dumps({"responseData": {"translatedText": "MYMEMORY WARNING: QUOTA"}}).encode()
        )


def test_keepalive_pool_reuse_stale_retry_and_no_double_timeout() -> None:
    import backend.translator as tr_mod

    req_counter = {"n": 0}

    class _PoolHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            req_counter["n"] += 1
            if self.path == "/slow":
                time.sleep(0.45)
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
                return
            if self.path == "/close":
                body = b"closed"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"alive"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _PoolHandler)
    port = int(httpd.server_address[1])
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    pool = tr_mod._KeepAlivePool()
    try:
        # 1) Keep-Alive stores connection, then reuses it
        st1, d1 = pool.request(urllib.request.Request(f"http://127.0.0.1:{port}/ok"), timeout=2.0)
        assert st1 == 200 and d1 == b"alive"
        assert ("http", "127.0.0.1", port) in pool._conns
        st2, d2 = pool.request(urllib.request.Request(f"http://127.0.0.1:{port}/ok"), timeout=2.0)
        assert st2 == 200 and d2 == b"alive"

        # 2) Connection: close does NOT keep socket in pool
        st3, d3 = pool.request(
            urllib.request.Request(f"http://127.0.0.1:{port}/close"), timeout=2.0
        )
        assert st3 == 200 and d3 == b"closed"
        assert ("http", "127.0.0.1", port) not in pool._conns

        # 3) Fresh connection timeout MUST fail once (~0.15s), NEVER double-hang (~0.30s+)!
        before_slow = req_counter["n"]
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            pool.request(urllib.request.Request(f"http://127.0.0.1:{port}/slow"), timeout=0.15)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.35
        assert req_counter["n"] - before_slow == 1
    finally:
        pool.close_all()
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=2.0)


def test_translator_cache_isolation_thinking_flags_and_refine_paths() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if "translate.googleapis.com" in req.full_url:
            return 200, json.dumps([[["使用令牌器处理令牌。", "x"]], None, "en"]).encode("utf-8")
        body = json.loads((req.data or b"{}").decode("utf-8"))
        calls.append((req.full_url, body))
        if "dashscope" in req.full_url:
            return 200, json.dumps({"choices": [{"message": {"content": "阿里云译文"}}]}).encode()
        if "siliconflow" in req.full_url:
            return 200, json.dumps({"choices": [{"message": {"content": "硅基译文"}}]}).encode()
        if "127.0.0.1:18181" in req.full_url:
            return 200, json.dumps({"choices": [{"message": {"content": "本地千问译文"}}]}).encode()
        if "bad-choices" in req.full_url:
            return 200, json.dumps({"choices": []}).encode()
        if req.full_url.endswith("/api/chat"):
            if "bad-ollama" in req.full_url:
                return 200, json.dumps({"message": {"content": 12345}}).encode()
            return 200, json.dumps({"message": {"content": "您的模型正在运行"}}).encode()
        return 200, json.dumps({"choices": [{"message": {"content": "您的模型正在运行"}}]}).encode()

    # 1) Free mode end-to-end runs NMT alias repair (is_free_nmt=True)
    tr_free = SubtitleTranslator(
        TranslatorConfig(mode="free", glossary=DEFAULT_TECH_GLOSSARY), http_opener=_opener
    )
    rf1 = tr_free.translate("The token uses the tokenizer.")
    assert rf1.zh == "使用分词器处理词元" and rf1.cached is False
    rf2 = tr_free.translate("The token uses the tokenizer.")
    assert rf2.zh == rf1.zh and rf2.cached is True
    assert tr_free.translate("").cached is True
    assert tr_free.translate("um, uh, like, yeah...").cached is True
    tr_free.close()

    # 2) Multi-endpoint cache isolation + Qwen3 thinking flags + LLM preserves "您" (is_free_nmt=False)
    tr = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
            api_key=SECRET_KEY,
            api_model="qwen3-8b",
            fallback_to_free=False,
        ),
        http_opener=_opener,
    )
    long_cue = "Hello thinking model running smoothly across multiple cloud endpoints today."
    r_ds = tr.translate(long_cue)
    assert r_ds.zh == "阿里云译文" and r_ds.cached is False
    assert calls[-1][1].get("enable_thinking") is False
    # Exact cache hit on same endpoint (>7 words -> context-independent key)
    r_ds2 = tr.translate(long_cue)
    assert r_ds2.cached is True and r_ds2.zh == "阿里云译文"
    assert len(tr._context) == 2  # recorded on both final hit & miss

    # Switch to SiliconFlow with SAME model & text -> MUST NOT hit DashScope cache!
    tr.update_config(
        TranslatorConfig(
            mode="openai",
            api_base="https://api.siliconflow.cn/v1",
            api_key=SECRET_KEY,
            api_model="qwen3-8b",
            fallback_to_free=False,
        )
    )
    r_sf = tr.translate(long_cue)
    assert r_sf.cached is False and r_sf.zh == "硅基译文"
    assert calls[-1][1].get("enable_thinking") is False

    # Localhost thinking model uses chat_template_kwargs.enable_thinking=False
    r_loc = tr.translate(
        long_cue,
        config_override=TranslatorConfig(
            mode="openai",
            api_base="http://127.0.0.1:18181/v1",
            api_model="qwen3-4b",
            fallback_to_free=False,
        ),
    )
    assert r_loc.zh == "本地千问译文"
    assert calls[-1][1].get("chat_template_kwargs") == {"enable_thinking": False}

    # Missing choices / invalid Ollama content / fallback_to_free=False returns error Result
    r_bad_oai = tr.translate(
        "Bad choices check.",
        config_override=TranslatorConfig(
            mode="openai",
            api_base="https://bad-choices.example/v1",
            api_key=SECRET_KEY,
            api_model="deepseek-chat",
            fallback_to_free=False,
        ),
        bypass_cache=True,
    )
    assert r_bad_oai.zh == "" and r_bad_oai.error is not None
    assert 0 <= r_bad_oai.elapsed_ms < 5000

    r_bad_ol = tr.translate(
        "Bad ollama check.",
        config_override=TranslatorConfig(
            mode="ollama",
            ollama_base="http://bad-ollama.local:11434",
            ollama_model="qwen2.5:7b",
            fallback_to_free=False,
        ),
        bypass_cache=True,
    )
    assert r_bad_ol.zh == "" and r_bad_ol.error is not None
    assert (
        tr._provider_cb_key(
            "ollama",
            TranslatorConfig(ollama_base="http://127.0.0.1:11434/", ollama_model="qwen3:4b"),
        )
        == "ollama:http://127.0.0.1:11434:qwen3:4b"
    )

    # LLM output is NOT run through _destiffen_zh_subtitle ("您" preserved in colloquial LLM output!)
    r_llm = tr.translate(
        "Your model is running cleanly.",
        config_override=TranslatorConfig(
            mode="openai",
            api_base="https://plain.example/v1",
            api_key=SECRET_KEY,
            api_model="deepseek-chat",
            style="colloquial",
            glossary="",
        ),
        bypass_cache=True,
    )
    assert r_llm.zh == "您的模型正在运行"
    assert "专业术语对照表" not in calls[-1][1]["messages"][0]["content"]

    # refine_with_context: already-Chinese, empty, free mode, adversarial failure -> free fallback
    r_zh_pass = tr.refine_with_context("这句本来就是中文。")
    assert r_zh_pass.zh == "这句本来就是中文。" and r_zh_pass.refined is True
    assert tr.refine_with_context("", "keep").cached is True
    r_ref_free = tr.refine_with_context(
        "The token uses the tokenizer.",
        "旧译文",
        config_override=TranslatorConfig(mode="free", glossary=DEFAULT_TECH_GLOSSARY),
    )
    assert r_ref_free.zh == "使用分词器处理词元" and r_ref_free.refined is True

    # Adversarial LLM output in refine_with_context with blank draft -> triggers free_fallback!
    def _bad_refine_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        if req.full_url.endswith("/chat/completions"):
            return 200, json.dumps(
                {"choices": [{"message": {"content": "<context>leak</context>"}}]}
            ).encode()
        return 200, json.dumps([[["润色兜底译文", "x"]], None, "en"]).encode("utf-8")

    tr_ref = SubtitleTranslator(
        TranslatorConfig(
            mode="openai",
            api_base="https://api.example.com/v1",
            api_key=SECRET_KEY,
            api_model="deepseek-chat",
            fallback_to_free=True,
        ),
        http_opener=_bad_refine_opener,
    )
    r_fb = tr_ref.refine_with_context("Validate refinement fallback.", "")
    assert r_fb.zh == "润色兜底译文" and r_fb.fallback_used is True and r_fb.refined is False
    assert 0 <= r_fb.elapsed_ms < 5000
    tr_ref.close()
    tr.close()


def test_local_mt_bugfixes_streaming_stop_symlink_and_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import stat

    import backend.local_mt as lmt_mod

    # 1) Low-level guards: _exceeds_content_length, _read_capped_bytes, _is_safe_zip_member, _pick_recommended_model
    assert lmt_mod._exceeds_content_length(None, 100) is False
    assert lmt_mod._exceeds_content_length({"Content-Length": "abc"}, 100) is False
    assert lmt_mod._exceeds_content_length({"Content-Length": "0000"}, 100) is False
    assert lmt_mod._exceeds_content_length({"Content-Length": "100"}, 100) is False
    assert lmt_mod._exceeds_content_length({"Content-Length": "101"}, 100) is True
    assert lmt_mod._is_safe_zip_member("/etc/passwd") is False
    assert lmt_mod._is_safe_zip_member("C:/evil.dll") is False
    assert lmt_mod._is_safe_zip_member("../evil.dll") is False
    assert lmt_mod._is_safe_zip_member("bin/llama-server.exe") is True
    assert lmt_mod._pick_recommended_model([], "fallback-id") == "fallback-id"
    assert lmt_mod._pick_recommended_model(["other", "qwen3:4b"]) == "qwen3:4b"

    class _FakeResp:
        def __init__(
            self,
            data: bytes,
            headers: dict[str, str] | None = None,
            url: str = "https://93.184.216.34/f",
        ) -> None:
            self._buf = io.BytesIO(data)
            self.headers = headers or {}
            self._url = url
            self.closed = False

        def read(self, amt: int = -1) -> bytes:
            return self._buf.read(amt)

        def geturl(self) -> str:
            return self._url

        def close(self) -> None:
            self.closed = True
            self._buf.close()

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_exc: Any) -> None:
            self.close()

    assert (
        lmt_mod._read_capped_bytes(_FakeResp(b"abcd", {"Content-Length": "4"}), 4, "t") == b"abcd"
    )
    with pytest.raises(ValueError, match="Content-Length"):
        lmt_mod._read_capped_bytes(_FakeResp(b"abcd", {"Content-Length": "5"}), 4, "t")
    with pytest.raises(ValueError, match="byte cap"):
        lmt_mod._read_capped_bytes(_FakeResp(b"abcde"), 4, "t")

    # 2) Symlink entries rejected in _extract_server_zip
    broadcaster = SSEBroadcaster()
    sub_q = broadcaster.subscribe()
    mgr = LocalMTManager(
        data_dir=tmp_path / "mt", broadcaster=broadcaster, port=18998, idle_unload_s=0
    )
    sym_zip = tmp_path / "symlink_server.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("bin/llama-server.exe")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, b"/etc/passwd")
    with pytest.raises(RuntimeError, match="符号链接"):
        mgr._extract_server_zip(sym_zip)

    # 3) Explicit nonexistent local_server_zip / local_model_path raises FileNotFoundError
    with pytest.raises(FileNotFoundError):
        mgr.start_install(local_server_zip=str(tmp_path / "missing.zip"), sync=True)
    with pytest.raises(FileNotFoundError):
        mgr.start_install(local_model_path=str(tmp_path / "missing.gguf"), sync=True)

    # 4) stop() while _downloading=True MUST NOT clobber active download stage/progress!
    with mgr._lock:
        mgr._downloading = True
        mgr._stage = "downloading"
        mgr._progress = 0.55
    while not sub_q.empty():
        sub_q.get_nowait()
    mgr.stop()
    st_dl = mgr.get_status()
    assert st_dl["downloading"] is True
    assert st_dl["stage"] == "downloading"
    assert st_dl["progress"] == 0.55
    assert sub_q.empty()  # did NOT publish bogus stopped/idle event!
    with mgr._lock:
        mgr._downloading = False
        mgr._stage = "idle"
        mgr._progress = 0.0

    # 5) Dead proc observed in is_running() cleans up _job_handle & cancels _idle_timer!
    closed_jobs: list[int] = []
    monkeypatch.setattr(
        lmt_mod, "_close_job_handle", lambda h: closed_jobs.append(h) if h else None
    )

    class _DeadProc:
        returncode = 1

        def poll(self) -> int:
            return 1

    fake_timer = threading.Timer(60.0, lambda: None)
    fake_timer.daemon = True
    fake_timer.start()
    with mgr._lock:
        mgr._proc = _DeadProc()  # type: ignore[assignment]
        mgr._job_handle = 12345
        mgr._idle_timer = fake_timer
    assert mgr.is_running() is False
    assert mgr._proc is None
    assert mgr._job_handle is None
    assert mgr._idle_timer is None
    assert closed_jobs == [12345]

    # 6) _open_url closes leaked response when final_url fails https/SSRF validation
    from clip_atlas.errors import InputError

    bad_redirect_resp = _FakeResp(b"evil", url="http://127.0.0.1/evil.bin")
    fake_opener_obj = type("O", (), {"open": lambda self, req, timeout=30.0: bad_redirect_resp})()
    monkeypatch.setattr(lmt_mod.urllib.request, "build_opener", lambda *a, **kw: fake_opener_obj)
    with pytest.raises(InputError):
        mgr._open_url("https://93.184.216.34/start.bin")
    assert bad_redirect_resp.closed is True

    # 7) Streamed local_server_zip + local_model_path sync install + idempotent already-running check
    good_zip = tmp_path / "good_server.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("llama-server.exe", b"MZ-exe")
        zf.writestr("ggml.dll", b"MZ-dll")
    good_model = tmp_path / "good_model.gguf"
    good_model.write_bytes(b"GGUF" + b"\x00" * 2048)

    class _FakeLiveProc:
        returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            self.returncode = 0
            return 0

    launched = {"n": 0}

    def _fake_launch() -> None:
        launched["n"] += 1
        with mgr._lock:
            mgr._proc = _FakeLiveProc()  # type: ignore[assignment]
        mgr._publish_progress(stage="running", progress=1.0, message="ok")

    monkeypatch.setattr(mgr, "_launch_server", _fake_launch)
    res_inst = mgr.start_install(
        local_server_zip=str(good_zip),
        local_model_path=str(good_model),
        sync=True,
    )
    assert res_inst["ok"] is True and res_inst["started"] is True
    assert launched["n"] == 1
    assert mgr.is_installed() is True
    assert mgr.is_running() is True
    assert not mgr.model_path.with_suffix(".gguf.tmp").exists()
    # Already-running start_install returns started=False without re-launching
    res_again = mgr.start_install(sync=True)
    assert res_again["ok"] is True and res_again["started"] is False
    # Idle unload timer arming & touch_activity
    mgr.set_idle_unload_s(60)
    assert mgr._idle_timer is not None
    mgr.touch_activity()
    assert mgr._idle_timer is not None
    mgr.stop()
    assert mgr.is_running() is False
    assert mgr.get_status()["stage"] == "stopped"

    # Real _launch_server uninstalled error + Vulkan -> CPU fallback + both-fail error
    mgr_uninst = LocalMTManager(data_dir=tmp_path / "mt_uninst", port=18997)
    with pytest.raises(RuntimeError, match="尚未安装"):
        mgr_uninst._launch_server()

    mgr_fb = LocalMTManager(data_dir=tmp_path / "mt_fb", port=18996)
    mgr_fb.server_dir.mkdir(parents=True, exist_ok=True)
    mgr_fb.models_dir.mkdir(parents=True, exist_ok=True)
    mgr_fb.server_exe.write_bytes(b"MZ")
    mgr_fb.model_path.write_bytes(b"G" * 2048)
    mgr_fb._gpu_backend = "vulkan"
    spawn_layers: list[int] = []

    def _fake_spawn(*, gpu_layers: int) -> tuple[bool, str]:
        spawn_layers.append(gpu_layers)
        return (False, "vk fail") if gpu_layers == -1 else (True, "")

    monkeypatch.setattr(mgr_fb, "_spawn_and_wait", _fake_spawn)
    mgr_fb._launch_server()
    assert spawn_layers == [-1, 0]
    assert mgr_fb._gpu_backend == "cpu"
    mgr_fb.stop()

    monkeypatch.setattr(mgr_fb, "_spawn_and_wait", lambda *, gpu_layers: (False, "cpu fail"))
    with pytest.raises(RuntimeError, match="cpu fail"):
        mgr_fb._launch_server()

    # 8) _resolve_llama_server_url parses GitHub releases JSON & _download_file rejects empty & reports progress
    monkeypatch.setattr(lmt_mod, "LLAMA_CPP_RELEASES_API", "https://93.184.216.34/releases")
    releases_json = json.dumps(
        [
            {
                "assets": [
                    {"name": "README.txt", "browser_download_url": "https://93.184.216.34/r.txt"},
                    {
                        "name": "llama-win-cpu-x64.zip",
                        "browser_download_url": "https://93.184.216.34/cpu.zip",
                    },
                    {
                        "name": "llama-win-vulkan-x64.zip",
                        "browser_download_url": "https://93.184.216.34/vk.zip",
                    },
                ]
            }
        ]
    ).encode("utf-8")
    mgr_dl = LocalMTManager(
        data_dir=tmp_path / "mt_dl",
        url_opener=lambda req, t: _FakeResp(
            releases_json, {"Content-Length": str(len(releases_json))}
        ),
    )
    mgr_dl._gpu_backend = "vulkan"
    assert mgr_dl._resolve_llama_server_url() == "https://93.184.216.34/vk.zip"
    mgr_dl._gpu_backend = "cpu"
    assert mgr_dl._resolve_llama_server_url() == "https://93.184.216.34/cpu.zip"

    # Empty download raises RuntimeError
    mgr_empty = LocalMTManager(
        data_dir=tmp_path / "mt_empty", url_opener=lambda req, t: _FakeResp(b"")
    )
    with pytest.raises(RuntimeError, match="为空"):
        mgr_empty._download_file(
            "https://93.184.216.34/a.bin",
            tmp_path / "mt_empty" / "a.bin",
            pct_start=0.0,
            pct_end=1.0,
            label="Empty",
        )

    # Valid download with Content-Length publishes progress and writes atomically
    payload_bytes = b"Z" * 1024
    mgr_ok = LocalMTManager(
        data_dir=tmp_path / "mt_ok",
        broadcaster=broadcaster,
        url_opener=lambda req, t: _FakeResp(
            payload_bytes, {"Content-Length": str(len(payload_bytes))}
        ),
    )
    out_file = tmp_path / "mt_ok" / "model.bin"
    mgr_ok._download_file(
        "https://93.184.216.34/model.bin",
        out_file,
        pct_start=0.2,
        pct_end=0.9,
        label="Model",
        max_bytes=2048,
    )
    assert out_file.read_bytes() == payload_bytes

    # 9) Mirror order in _install_worker ("on" tries hf-mirror first; "off" only direct)
    monkeypatch.setattr(lmt_mod, "HF_DIRECT_MODEL_URL", "https://93.184.216.34/direct.gguf")
    monkeypatch.setattr(lmt_mod, "HF_MIRROR_MODEL_URL", "https://93.184.216.34/hf-mirror.gguf")
    seen_urls: list[str] = []

    def _fail_opener(req: urllib.request.Request, t: float) -> Any:
        seen_urls.append(req.full_url)
        raise OSError("network down")

    mgr_mir = LocalMTManager(data_dir=tmp_path / "mt_mir", url_opener=_fail_opener)
    mgr_mir.server_dir.mkdir(parents=True, exist_ok=True)
    mgr_mir.server_exe.write_bytes(b"exe")
    mgr_mir._install_worker(hf_mirror="on")
    assert seen_urls == [lmt_mod.HF_MIRROR_MODEL_URL, lmt_mod.HF_DIRECT_MODEL_URL]
    assert mgr_mir.get_status()["stage"] == "error"

    seen_urls.clear()
    mgr_mir._install_worker(hf_mirror="off")
    assert seen_urls == [lmt_mod.HF_DIRECT_MODEL_URL]
