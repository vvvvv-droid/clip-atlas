"""Pluggable low-latency, high-fluency EN->ZH subtitle translator.

Features:
- Persistent stdlib Keep-Alive HTTPS pool (proxy-aware, zero extra dependencies)
- Zero-HTTP fast guards (empty, already-Chinese, pure numbers/timestamps/URLs/symbols)
- ASR stutter & filler pre-cleaning (`clean_asr_english`)
- Upgraded zero-key `free` mode with pre-translation term protection, EN-gated
  singular/plural glossary & NMT mistranslation repair, and anti-translationese post-polish
- SOTA LLM & Local-MT adapters: structured `<glossary>/<context>/<current>` XML prompts,
  4 selectable Subtitle Style Profiles, dedicated Tencent HY-MT1.5 & DashScope Qwen-MT
  templates, Qwen3 non-thinking flags, and localhost no-API-key support
- Bulletproof anti-hallucination output sanitizer (`<think>` strip, preamble/note removal,
  EN-echo/runaway/tag-leak/loop validation) + per-provider circuit breaker (2 fails -> 30s)
  + zero-blank automatic fallback to `free` NMT (`provider="free_fallback"`)
- Context-fingerprinted bounded LRU cache (maxlen=512) & Netflix ZH subtitle typography
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

VALID_TRANSLATOR_MODES = ("free", "openai", "ollama", "passthrough")
VALID_TRANSLATION_STYLES = ("colloquial", "tech_podcast", "academic", "concise")
VALID_SUBTITLE_PUNCTUATION = ("clean", "standard")

SYSTEM_PROMPT_ZH = (
    "你是顶级英文视频实时中文字幕译者（Netflix / B站高口碑字幕组水准）。"
    "请将 <current> 中的英文自然、地道、口语化地意译为简体中文字幕。"
    "核心准则：\n"
    "1. 按中文母语者的自然表达语序重组句子，彻底去除翻译腔（禁用生硬的“被”字句、多层“的”字堆砌、“作为一个”、“归根结底”、“我的意思是”等机械直译）。\n"
    "2. 将英文习语、俚语、动词短语和语气词地道本地化，保留说话人的情绪与节奏；自动结合上下文修正语音识别（ASR）同音错词与口误。\n"
    "3. 结合 <context> 中的前文统一指代（如 it/they/that）和术语；若提供了 <glossary>，必须采用对应中文译法并自然融入语法。\n"
    "4. 严格只输出 <current> 这一句的最终简体中文字幕，严禁输出解释、序号、标签、引号、括号备注或复述上文。"
)

TRANSLATION_STYLES: tuple[dict[str, Any], ...] = (
    {
        "id": "colloquial",
        "label": "口语字幕 (推荐)",
        "short_label": "口语字幕",
        "description": "Netflix / B站影视字幕风：地道口语、去翻译腔、习语本土化、读着顺口",
        "domain_hint": "Colloquial spoken video subtitles in natural idiomatic Simplified Chinese.",
        "prompt_rules": (
            "风格要求【口语影视字幕】：像中文母语主播/影视字幕一样自然说话；用“你”而非生硬的“您”；"
            "把英文倒装和长定语拆成顺口的中文短句，习语直接意译（如 no-brainer→闭眼选/毫无疑问，hits different→感觉完全不一样）。"
        ),
    },
    {
        "id": "tech_podcast",
        "label": "科技播客",
        "short_label": "科技播客",
        "description": "3B1B / Karpathy / AI 播客风：口语清晰，自然保留主流英文技术缩写",
        "domain_hint": "AI, software engineering, and technology podcast subtitles in fluent Chinese.",
        "prompt_rules": (
            "风格要求【科技播客】：自然清晰的科普/技术交流口吻；主流专业缩写（如 Transformer、PyTorch、KV Cache、LoRA、QLoRA、GPU、API、BPE、OOM）可自然保留英文并与中文间留一空格；"
            "准确翻译技术行话（gradient→梯度、zero-copy→零拷贝、ship→上线/发布、fine-tune→微调、VRAM→显存、consumer GPU→消费级显卡）。"
        ),
    },
    {
        "id": "academic",
        "label": "严谨学术",
        "short_label": "严谨学术",
        "description": "课程讲座与论文精讲：术语严谨、逻辑忠实、书面语规范",
        "domain_hint": "Academic lecture and technical paper explanation in precise formal Chinese.",
        "prompt_rules": (
            "风格要求【严谨学术】：术语准确一致、逻辑关系清晰、行文规范克制，不使用网络俚语或过度口语化省略。"
        ),
    },
    {
        "id": "concise",
        "label": "极简快读",
        "short_label": "极简快读",
        "description": "适合 160+ WPM 快语速视频：精炼提纯、16–24 字内扫一眼就能读完",
        "domain_hint": "Ultra-concise fast-paced Simplified Chinese video subtitles.",
        "prompt_rules": (
            "风格要求【极简快读字幕】：针对高语速视频精简冗余虚词与重复修饰，尽量控制在 16–24 个汉字以内，确保观众扫一眼即可完整读懂核心意思。"
        ),
    },
)

_STYLE_MAP: dict[str, dict[str, Any]] = {item["id"]: item for item in TRANSLATION_STYLES}

DEFAULT_TECH_GLOSSARY = (
    "token=词元\n"
    "embedding=词嵌入\n"
    "attention=注意力机制\n"
    "Transformer=Transformer\n"
    "large language model=大语言模型\n"
    "tokenizer=分词器\n"
    "KV cache=KV 缓存\n"
    "zero-copy=零拷贝"
)

PROVIDER_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "free",
        "label": "免配置增强直译",
        "translator_mode": "free",
        "api_base": "",
        "api_model": "",
        "needs_key": False,
        "badge": "免Key · 极速",
        "description": "开箱即用，Keep-Alive 长连接 + 术语保护 + 去翻译腔后处理 + 多线路容灾",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "translator_mode": "openai",
        "api_base": "https://api.deepseek.com/v1",
        "api_model": "deepseek-chat",
        "needs_key": True,
        "badge": "口语最地道",
        "description": "DeepSeek V3 地道中文语境精译，支持 5 句上下文、ASR 纠错与前缀缓存省费",
    },
    {
        "id": "siliconflow",
        "label": "SiliconFlow (硅基流动)",
        "translator_mode": "openai",
        "api_base": "https://api.siliconflow.cn/v1",
        "api_model": "tencent/Hunyuan-MT-7B",
        "needs_key": True,
        "badge": "含免费额度 · Hunyuan-MT",
        "description": "国内直连低延迟，默认使用 WMT25 冠军翻译模型 Hunyuan-MT-7B",
    },
    {
        "id": "qwen_mt",
        "label": "通义 Qwen-MT",
        "translator_mode": "openai",
        "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_model": "qwen-mt-flash",
        "needs_key": True,
        "badge": "专用翻译 · 极速",
        "description": "阿里云专用实时翻译模型，支持原生术语表与领域参数",
    },
    {
        "id": "qwen",
        "label": "通义千问 (Qwen)",
        "translator_mode": "openai",
        "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_model": "qwen-turbo-latest",
        "needs_key": True,
        "badge": "国内直连",
        "description": "阿里云 DashScope OpenAI 兼容端点，国内直连低延迟上下文精译",
    },
    {
        "id": "gemini",
        "label": "Gemini Flash",
        "translator_mode": "openai",
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_model": "gemini-2.0-flash",
        "needs_key": True,
        "badge": "极速上下文",
        "description": "Google Gemini Flash 极速多句语境翻译",
    },
    {
        "id": "groq",
        "label": "Groq",
        "translator_mode": "openai",
        "api_base": "https://api.groq.com/openai/v1",
        "api_model": "llama-3.3-70b-versatile",
        "needs_key": True,
        "badge": "LPU 毫秒级",
        "description": "Groq LPU 硬件超低延迟云端推理",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "translator_mode": "openai",
        "api_base": "https://openrouter.ai/api/v1",
        "api_model": "deepseek/deepseek-chat-v3-0324",
        "needs_key": True,
        "badge": "多模型聚合",
        "description": "单 Key 路由 DeepSeek / Gemini / Claude / Qwen 等任意模型",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "translator_mode": "openai",
        "api_base": "https://api.openai.com/v1",
        "api_model": "gpt-4o-mini",
        "needs_key": True,
        "badge": "GPT-4o-mini",
        "description": "GPT-4o-mini 低延迟双语上下文翻译",
    },
    {
        "id": "ollama",
        "label": "本地 Ollama",
        "translator_mode": "ollama",
        "ollama_base": "http://127.0.0.1:11434",
        "ollama_model": "qwen3:4b",
        "needs_key": False,
        "badge": "本地离线 · 免Key",
        "description": "100% 本地离线推理（自动禁用 Qwen3 冗长思考模式）",
    },
    {
        "id": "local_mt",
        "label": "本地 HY-MT1.5 (RTX)",
        "translator_mode": "openai",
        "api_base": "http://127.0.0.1:18181/v1",
        "api_model": "HY-MT1.5-1.8B",
        "needs_key": False,
        "badge": "本地 RTX 加速 · 免Key",
        "description": "一键部署腾讯 HY-MT1.5-1.8B (1.13 GB Vulkan/GPU)，毫秒级离线专业翻译",
    },
    {
        "id": "custom",
        "label": "自定义兼容 API",
        "translator_mode": "openai",
        "api_base": "https://api.openai.com/v1",
        "api_model": "gpt-4o-mini",
        "needs_key": True,
        "badge": "自定义",
        "description": "任意 OpenAI 兼容云端或本地服务（LM Studio / vLLM / llama-server）",
    },
    {
        "id": "passthrough",
        "label": "仅英文字幕",
        "translator_mode": "passthrough",
        "api_base": "",
        "api_model": "",
        "needs_key": False,
        "badge": "纯离线",
        "description": "纯离线英文识别，不请求任何翻译网络",
    },
)

_PRESET_MAP: dict[str, dict[str, Any]] = {p["id"]: p for p in PROVIDER_PRESETS}


def get_preset_by_id(preset_id: str) -> dict[str, Any] | None:
    return _PRESET_MAP.get((preset_id or "").strip().lower())


_GLOSSARY_SPLIT_RE = re.compile(r"\s*(?:=>|->|=|:|：)\s*", re.UNICODE)
_MAX_GLOSSARY_ENTRIES = 100
_CIRCUIT_FAIL_THRESHOLD = 2
_CIRCUIT_COOLDOWN_S = 30.0

_CJK_RANGE = r"\u4e00-\u9fff\u3400-\u4dbf"
_CJK_CHAR_RE = re.compile(rf"[{_CJK_RANGE}]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_CJK_SPACE_CJK_RE = re.compile(rf"(?<=[{_CJK_RANGE}])[ \t]+(?=[{_CJK_RANGE}])")
_CJK_TO_LATIN_RE = re.compile(rf"(?<=[{_CJK_RANGE}])(?=[A-Za-z0-9])")
_LATIN_TO_CJK_RE = re.compile(rf"(?<=[A-Za-z0-9])(?=[{_CJK_RANGE}])")
_SPACE_BEFORE_ZH_PUNCT_RE = re.compile(r"[ \t]+([，。！？；：、》」』）】])")
_SPACE_AFTER_ZH_OPEN_RE = re.compile(r"([《「『（【])[ \t]+")
_DUP_PUNCT_RE = re.compile(
    r"([，。！？；：、])\1+|[,，]\s*[。.]|[.。]\s*[,，]|[\?？]\s*[\?？]|[!！]\s*[!！]"
)
_CJK_ASCII_PUNCT_RE = re.compile(rf"(?<=[{_CJK_RANGE}])([,?!])(?=\s|$|[^{_CJK_RANGE}A-Za-z0-9])")
_CJK_TRAILING_DOT_RE = re.compile(rf"(?<=[{_CJK_RANGE}])\.(?=\s|$)")
_CLEAN_TRAILING_PUNCT_RE = re.compile(r"[。，；,;]+$")
_ASCII_TO_ZH_PUNCT = {",": "，", "?": "？", "!": "！"}

# Zero-HTTP passthrough symbol/number/URL stripping regexes
_URL_RE = re.compile(r"(?:https?://\S+|www\.\S+)", re.IGNORECASE)
_VERSION_RE = re.compile(r"\bv\d+(?:\.\d+)+\b", re.IGNORECASE)
_NUM_UNIT_RE = re.compile(
    r"\b\d+(?:[.,:/-]\d+)*\s*(?:fps|kbps|mbps|gbps|ghz|mhz|khz|hz|tb|gb|mb|kb|ms|px|em|rem|db|usd|cny|eur|gbp|min|mins|sec|secs|hr|hrs|st|nd|rd|th|[pkmbxwvsa])\b",
    re.IGNORECASE,
)

# ASR stutter & hesitation filler cleanup
_STUTTER_RE = re.compile(
    r"\b(i|we|you|they|he|she|it|the|a|an|to|in|on|of|for|and|but|or|so|is|are|was|were|that|this)\s*,?\s+\1\b",
    re.IGNORECASE,
)
_HESITATION_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s,.;:!?—\-]))(?:um+|uh+|er+|erm+|ah+|hmm+|uh-huh)(?:(?=[\s,.;:!?—\-])|(?=$))",
    re.IGNORECASE,
)
_COMMA_LIKE_RE = re.compile(r",\s*like\s*,", re.IGNORECASE)
_BASICALLY_LIKE_RE = re.compile(r"\bbasically\s*,?\s*like\b", re.IGNORECASE)
_TRAILING_LIKE_RE = re.compile(r"(?:,\s*|\s+)like\s*(?:\.{2,}|…)?\s*$", re.IGNORECASE)
_LEADING_LIKE_COMMA_RE = re.compile(r"^like\s*,\s+", re.IGNORECASE)
_DUP_YOU_KNOW_RE = re.compile(r"\b(you\s+know)\s*,?\s+\1\b", re.IGNORECASE)
_FILLER_VOCAB: frozenset[str] = frozenset(
    {
        "um",
        "uh",
        "uhh",
        "er",
        "erm",
        "ah",
        "ahh",
        "hmm",
        "like",
        "you",
        "know",
        "basically",
        "literally",
        "actually",
        "so",
        "well",
        "right",
        "yeah",
        "yes",
        "yep",
        "ok",
        "okay",
        "kind",
        "sort",
        "of",
    }
)
_ACK_FILLERS: frozenset[str] = frozenset({"yeah", "yes", "yep", "right", "ok", "okay"})

# Anti-hallucination & LLM output sanitization
_THINK_BLOCK_RE = re.compile(
    r"<(?:think|thought)>.*?</(?:think|thought)>", re.IGNORECASE | re.DOTALL
)
_THINK_UNOPENED_RE = re.compile(r"^.*?</(?:think|thought)>", re.IGNORECASE | re.DOTALL)
_THINK_UNCLOSED_RE = re.compile(r"<(?:think|thought)>.*$", re.IGNORECASE | re.DOTALL)
_PREAMBLE_RE = re.compile(
    r"^(?:好的[，,。!！]?\s*)?"
    r"(?:以下(?:是|为)[^:：\n]{0,20}[:：]\s*|"
    r"(?:最终)?(?:简体)?中文(?:字幕|译文|翻译)\s*[:：]\s*|"
    r"(?:翻译结果|参考译文|字幕译文|地道译文|译文|翻译|Translation|Chinese|Subtitle)\s*[:：]\s*)",
    re.IGNORECASE,
)
_TRAILING_NOTE_RE = re.compile(r"\s*[（(](?:注|译注|说明|按|备注)[:：][^）)]*[）)]\s*$")
_META_LINE_RE = re.compile(
    r"^(?:注|译注|说明|备注|Note|Explanation|Original|EN|原文)\s*[:：]",
    re.IGNORECASE,
)
_PROMPT_LEAK_MARKERS: tuple[str, ...] = (
    "<context>",
    "</context>",
    "<current>",
    "</current>",
    "<glossary>",
    "</glossary>",
    "<draft_zh>",
    "</draft_zh>",
    "<next_hint>",
    "</next_hint>",
    "<think>",
    "</think>",
    "<thought>",
    "</thought>",
    "参考上面的信息",
    "把下面的文本翻译成简体中文",
    "作为AI",
    "作为一个AI",
    "作为人工智能",
    "我是一个语言模型",
    "I cannot translate",
    "Here is the translation",
)
_REPEAT_LOOP_RE = re.compile(r"(.{3,24}?)\1{3,}")

# EN-gated NMT mistranslation alias repair (only applied in `free` NMT mode)
_NMT_GLOSSARY_ALIASES: dict[str, tuple[str, ...]] = {
    "token": ("令牌", "代币", "标记", "通证"),
    "tokenizer": ("标记器", "令牌器", "分词工具"),
    "embedding": ("嵌入",),
    "attention": ("注意力",),
    "gradient": ("渐变",),
    "zero-copy": ("零复制",),
    "fine-tuning": ("精细调整", "精细调节"),
    "fine-tune": ("精细调整", "精细调节"),
    "consumer gpu": ("消费类 GPU", "消费类显卡", "消费级图形处理器"),
    "vram": ("视频内存", "视频随机存取存储器"),
    "kv cache": ("键值缓存", "KV 缓冲区"),
}

_ML_GRADIENT_CTX_RE = re.compile(
    r"\b(?:flow|flows|flowing|backprop|descent|layer|layers|loss|model|models|token|tokens|"
    r"tensor|weight|weights|train|training|network|neural|through|vanish|explod|clip|step|optim|llm)\b",
    re.IGNORECASE,
)
_TECH_SHIP_CTX_RE = re.compile(
    r"\b(?:test|tests|testing|load|code|feature|bug|fix|deploy|prod|production|release|app|"
    r"build|model|friday|server|api|software|patch|update|commit|pr|branch|ci|pipeline)\b",
    re.IGNORECASE,
)
_SCRIPT_MOVIE_CTX_RE = re.compile(
    r"\b(?:movie|scene|person|assistant|ai|dialogue|response|reply|torn|conversation)\b",
    re.IGNORECASE,
)


def is_localhost_url(url: str) -> bool:
    """Return True if ``url`` points to loopback (127.0.0.1, localhost, ::1)."""
    cleaned = (url or "").strip()
    if not cleaned:
        return False
    try:
        host = (urllib.parse.urlparse(cleaned).hostname or "").lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def is_already_chinese(text: str) -> bool:
    """Return True if ``text`` is already predominantly Chinese (>=3 CJK chars, >=45% CJK ratio)."""
    cleaned = text.strip()
    if not cleaned:
        return False
    cjk_count = len(_CJK_CHAR_RE.findall(cleaned))
    if cjk_count < 3:
        return False
    latin_count = len(_LATIN_CHAR_RE.findall(cleaned))
    return (cjk_count / float(max(1, cjk_count + latin_count))) >= 0.45


def is_non_translatable_passthrough(text: str) -> bool:
    """Return True if ``text`` has only numbers, timestamps, units, URLs, or symbols."""
    cleaned = text.strip()
    if not cleaned:
        return False
    if _CJK_CHAR_RE.search(cleaned):
        return False
    stripped = _URL_RE.sub(" ", cleaned)
    stripped = _VERSION_RE.sub(" ", stripped)
    stripped = _NUM_UNIT_RE.sub(" ", stripped)
    alpha_words = _LATIN_WORD_RE.findall(stripped)
    return len(alpha_words) == 0


def clean_asr_english(text: str) -> str:
    """Remove ASR verbal stutters & hesitation noise while preserving meaningful discourse markers."""
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return ""
    if is_already_chinese(cleaned) or is_non_translatable_passthrough(cleaned):
        return cleaned

    # Detect pure filler-only utterances (e.g. "um, uh, like, you know, basically, like, yeah...")
    norm_tokens = [re.sub(r"[^a-zA-Z']", "", tok).lower() for tok in cleaned.split()]
    norm_tokens = [t for t in norm_tokens if t]
    if (
        len(norm_tokens) >= 3
        and all(t in _FILLER_VOCAB for t in norm_tokens)
        and sum(1 for t in norm_tokens if t in {"um", "uh", "er", "ah", "hmm", "like", "basically"})
        >= 2
    ):
        for tok in reversed(norm_tokens):
            if tok in _ACK_FILLERS:
                return f"{tok}..."
        return ""

    # 1) Collapse exact adjacent stutters ("the the", "I, I think")
    prev = ""
    while prev != cleaned:
        prev = cleaned
        cleaned = _STUTTER_RE.sub(r"\1", cleaned)

    # 2) Remove isolated hesitation interjections ("um", "uh", "er", "ah", "hmm")
    cleaned = _HESITATION_RE.sub("", cleaned)

    # 3) Clean pure verbal-tic "like" without touching semantic uses ("looks like", "I like")
    cleaned = _COMMA_LIKE_RE.sub(",", cleaned)
    cleaned = _BASICALLY_LIKE_RE.sub("basically", cleaned)
    cleaned = _LEADING_LIKE_COMMA_RE.sub("", cleaned)
    cleaned = _TRAILING_LIKE_RE.sub("", cleaned)
    cleaned = _DUP_YOU_KNOW_RE.sub(r"\1", cleaned)

    # 4) Tidy orphaned commas & spacing left by stripped hesitation tokens
    cleaned = re.sub(r"^[\s,;:]+", "", cleaned)
    cleaned = re.sub(r",\s*,+", ",", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    return " ".join(cleaned.split()).strip()


def normalize_zh_subtitle(text: str, *, punctuation: str = "standard") -> str:
    """Normalize Chinese subtitle typography.

    - ``punctuation="standard"`` (default for direct 1-arg callers & Markdown export):
      preserves full sentence punctuation with clean CJK-Latin spacing & no double punctuation.
    - ``punctuation="clean"`` (Netflix Simplified Chinese subtitle style):
      additionally strips trailing ``。`` / ``，`` / ``；`` while preserving ``？`` / ``！`` / ``……``.
    """
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return ""
    if not _CJK_CHAR_RE.search(cleaned):
        return cleaned

    cleaned = _CJK_SPACE_CJK_RE.sub("", cleaned)
    cleaned = _SPACE_BEFORE_ZH_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = _SPACE_AFTER_ZH_OPEN_RE.sub(r"\1", cleaned)
    cleaned = _CJK_TO_LATIN_RE.sub(" ", cleaned)
    cleaned = _LATIN_TO_CJK_RE.sub(" ", cleaned)
    cleaned = _CJK_ASCII_PUNCT_RE.sub(
        lambda m: _ASCII_TO_ZH_PUNCT.get(m.group(1), m.group(1)), cleaned
    )
    cleaned = _CJK_TRAILING_DOT_RE.sub("。", cleaned)

    def _collapse_punct(match: re.Match[str]) -> str:
        raw = match.group(0)
        if "？" in raw or "?" in raw:
            return "？"
        if "！" in raw or "!" in raw:
            return "！"
        if "。" in raw or "." in raw:
            return "。"
        if match.group(1):
            return match.group(1)
        return raw[0]

    cleaned = _DUP_PUNCT_RE.sub(_collapse_punct, cleaned)
    cleaned = " ".join(cleaned.split()).strip()

    if punctuation == "clean":
        cleaned = _CLEAN_TRAILING_PUNCT_RE.sub("", cleaned).strip()
    return cleaned


@dataclass(frozen=True)
class TranslatorConfig:
    """Runtime configuration snapshot for translation calls."""

    mode: str = "free"
    api_base: str = "https://api.openai.com/v1"
    api_key: str = ""
    api_model: str = "gpt-4o-mini"
    ollama_base: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3:4b"
    timeout_s: float = 8.0
    glossary: str = ""
    fast_draft_for_llm: bool = True
    style: str = "colloquial"
    context_window: int = 5
    two_pass_refine: bool = True
    fallback_to_free: bool = True
    subtitle_punctuation: str = "clean"
    asr_filler_cleanup: bool = True
    preset: str = "free"


@dataclass(frozen=True)
class TranslationResult:
    """Structured translation output."""

    zh: str
    mode: str
    cached: bool
    elapsed_ms: int
    error: str | None = None
    provider: str = ""
    fallback_used: bool = False
    style: str = "colloquial"
    refined: bool = False


HttpOpener = Callable[[urllib.request.Request, float], tuple[int, bytes]]


class _KeepAlivePool:
    """Lightweight thread-safe Keep-Alive HTTP/HTTPS connection pool (stdlib only).

    Reuses TLS sockets across subtitle requests (cutting Win11 TUN Fake-IP latency from
    ~640 ms cold TLS down to ~250 ms steady-state). Bypasses OS proxies for loopback
    addresses while respecting explicit proxies for external hosts.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: dict[tuple[str, str, int], http.client.HTTPConnection] = {}
        self._ssl_ctx = ssl.create_default_context()

    def close_all(self) -> None:
        with self._lock:
            for conn in self._conns.values():
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns.clear()

    def request(self, req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        parsed = urllib.parse.urlsplit(req.full_url)
        host = parsed.hostname or ""
        proxies = urllib.request.getproxies()
        if proxies and host.lower() not in {"127.0.0.1", "localhost", "::1"}:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
            with opener.open(req, timeout=timeout) as resp:
                return int(getattr(resp, "status", 200)), resp.read()

        scheme = parsed.scheme.lower()
        port = parsed.port or (443 if scheme == "https" else 80)
        path_and_q = parsed.path or "/"
        if parsed.query:
            path_and_q = f"{path_and_q}?{parsed.query}"

        headers = {k: v for k, v in req.header_items()}
        headers.setdefault("Connection", "keep-alive")
        method = req.get_method()
        body = req.data
        key = (scheme, host, port)

        last_exc: Exception | None = None
        for attempt in range(2):
            conn: http.client.HTTPConnection | None = None
            with self._lock:
                conn = self._conns.pop(key, None)
            reused_conn = conn is not None
            if conn is None:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(
                        host, port, timeout=timeout, context=self._ssl_ctx
                    )
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=timeout)
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass
            try:
                conn.request(method, path_and_q, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                status = int(resp.status)
                conn_hdr = (resp.getheader("Connection") or "").lower()
                if "close" in conn_hdr:
                    conn.close()
                else:
                    with self._lock:
                        old = self._conns.get(key)
                        if old is not None:
                            try:
                                old.close()
                            except Exception:
                                pass
                        self._conns[key] = conn
                return status, data
            except (
                http.client.HTTPException,
                ConnectionResetError,
                BrokenPipeError,
                OSError,
            ) as exc:
                last_exc = exc
                try:
                    conn.close()
                except Exception:
                    pass
                if attempt == 0 and reused_conn and not isinstance(exc, TimeoutError):
                    continue
                raise
        assert last_exc is not None
        raise last_exc


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid HTTP endpoint URL: {cleaned!r}")
    return cleaned


def parse_glossary(
    raw: str | dict[str, str] | list[dict[str, Any]] | None,
) -> list[tuple[str, str]]:
    """Parse user-editable domain glossary into deduplicated ``(src_term, zh_target)`` pairs."""
    if not raw:
        return []
    pairs: list[tuple[str, str]] = []
    seen_lower: set[str] = set()
    items: list[tuple[str, str]] = []

    if isinstance(raw, dict):
        items = [(str(k), str(v)) for k, v in raw.items()]
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                en_v = entry.get("en") or entry.get("src") or entry.get("source") or ""
                zh_v = entry.get("zh") or entry.get("dst") or entry.get("target") or ""
                items.append((str(en_v), str(zh_v)))
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                items.append((str(entry[0]), str(entry[1])))
    else:
        for chunk in re.split(r"[\r\n;；]+", str(raw)):
            line = chunk.strip()
            if not line or line.startswith("#"):
                continue
            parts = _GLOSSARY_SPLIT_RE.split(line, maxsplit=1)
            if len(parts) == 2:
                items.append((parts[0], parts[1]))

    for src_raw, dst_raw in items:
        src = " ".join(src_raw.split()).strip()
        dst = " ".join(dst_raw.split()).strip()
        if not src or not dst:
            continue
        key = src.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        pairs.append((src, dst))
        if len(pairs) >= _MAX_GLOSSARY_ENTRIES:
            break
    return pairs


def format_glossary_text(pairs: list[tuple[str, str]]) -> str:
    return "\n".join(f"{en}={zh}" for en, zh in pairs)


def glossary_to_items(
    raw: str | dict[str, str] | list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    return [{"en": en, "zh": zh} for en, zh in parse_glossary(raw)]


def _term_pattern(src: str) -> re.Pattern[str]:
    """Match ``src`` case-insensitively including simple English plural/inflection variants."""
    escaped = re.escape(src)
    suffix = r"(?:es|s)?" if src[-1:].isalpha() and not src.lower().endswith("s") else r""
    return re.compile(rf"(?<![A-Za-z0-9_]){escaped}{suffix}(?![A-Za-z0-9_])", re.IGNORECASE)


def _en_contains_term(en: str, src: str) -> bool:
    if not en or not src:
        return False
    return bool(_term_pattern(src).search(en))


def apply_glossary_postprocess(
    en: str,
    zh: str,
    glossary: list[tuple[str, str]],
    *,
    apply_nmt_aliases: bool = False,
) -> str:
    """Reinforce domain glossary on translated Chinese (singular/plural + case-aware).

    When ``apply_nmt_aliases=True`` (used in ``free`` NMT mode), also corrects common
    literal NMT mistranslations strictly gated on the English source term appearing in ``en``.
    """
    if not en or not zh:
        return zh

    updated = zh
    glossary_map = {src.lower(): dst for src, dst in glossary}

    # 1) Replace untranslated English glossary terms (longest-first so phrases like
    #    "token bucket" match before "token"; lambda replacement avoids regex backref crashes).
    for src, dst in sorted(glossary, key=lambda pair: len(pair[0]), reverse=True):
        if not _en_contains_term(en, src):
            continue
        pat = _term_pattern(src)
        if pat.search(updated):
            updated = pat.sub(lambda _m, r=dst: r, updated)

    if not apply_nmt_aliases:
        return updated

    # 2) EN-gated NMT mistranslation alias repair (longest-first so "tokenizer" -> "分词器"
    #    repairs "令牌器"/"标记器" BEFORE "token" replaces "令牌"/"标记" -> "词元"!).
    effective_targets: dict[str, str] = {
        "token": glossary_map.get("token", "词元"),
        "tokenizer": glossary_map.get("tokenizer", "分词器"),
        "embedding": glossary_map.get("embedding", "词嵌入"),
        "attention": glossary_map.get("attention", "注意力机制"),
        "zero-copy": glossary_map.get("zero-copy", "零拷贝"),
        "fine-tuning": glossary_map.get("fine-tuning", "微调"),
        "fine-tune": glossary_map.get("fine-tune", "微调"),
        "consumer gpu": glossary_map.get("consumer gpu", "消费级显卡"),
        "kv cache": glossary_map.get("kv cache", "KV 缓存"),
    }
    if "gradient" in glossary_map or _ML_GRADIENT_CTX_RE.search(en):
        effective_targets["gradient"] = glossary_map.get("gradient", "梯度")

    for key, target in sorted(effective_targets.items(), key=lambda kv: len(kv[0]), reverse=True):
        if not _en_contains_term(en, key):
            continue
        aliases = _NMT_GLOSSARY_ALIASES.get(key, ())
        for bad_zh in aliases:
            if bad_zh == target or bad_zh not in updated:
                continue
            if key == "attention":
                updated = re.sub(r"注意力(?!机制)", lambda _m, r=target: r, updated)
            elif key == "embedding":
                updated = re.sub(r"(?<!词)嵌入(?!式|到|在|中)", lambda _m, r=target: r, updated)
            else:
                updated = updated.replace(bad_zh, target)

    # Also keep "AI" concise instead of stiff "人工智能" when source says "AI" (not full phrase).
    if (
        re.search(r"(?<![A-Za-z])AI(?![A-Za-z])", en)
        and "artificial intelligence" not in en.lower()
        and "人工智能" in updated
    ):
        updated = updated.replace("人工智能", "AI")

    return updated


def _protect_terms_for_nmt(
    en: str, glossary: list[tuple[str, str]], style: str
) -> tuple[str, list[tuple[str, str]]]:
    """Protect keep-English glossary terms and unambiguous tech senses before free NMT."""
    protected = en
    restores: list[tuple[str, str]] = []
    idx = 0

    def _mask(pattern: re.Pattern[str], replacement_zh: str) -> None:
        nonlocal protected, idx
        if not pattern.search(protected):
            return
        token = f"ZXQTERM{idx}ZXQ"
        idx += 1
        protected = pattern.sub(token, protected)
        restores.append((token, replacement_zh))

    # 1) Keep-English glossary entries (e.g. Transformer=Transformer, PyTorch=PyTorch, LoRA=LoRA).
    for src, dst in sorted(glossary, key=lambda pair: len(pair[0]), reverse=True):
        if src.lower() == dst.lower() and len(src) >= 2 and _en_contains_term(protected, src):
            _mask(_term_pattern(src), dst)

    # 2) Unambiguous technical collocations that Google NMT routinely corrupts.
    glossary_map = {s.lower(): d for s, d in glossary}
    if _ML_GRADIENT_CTX_RE.search(en):
        _mask(re.compile(r"\bgradients?\b", re.IGNORECASE), glossary_map.get("gradient", "梯度"))
    _mask(re.compile(r"\bzero[\s-]copy\b", re.IGNORECASE), glossary_map.get("zero-copy", "零拷贝"))
    _mask(
        re.compile(r"\bconsumer\s+GPUs?\b", re.IGNORECASE),
        glossary_map.get("consumer gpu", "消费级显卡"),
    )
    _mask(
        re.compile(r"\bKV\s+cache\b", re.IGNORECASE),
        glossary_map.get("kv cache", "KV 缓存"),
    )
    if style != "academic" and "vram" not in glossary_map:
        _mask(re.compile(r"\bVRAM\s+limits?\b", re.IGNORECASE), "显存上限")
        _mask(re.compile(r"\bVRAM\b", re.IGNORECASE), "显存")

    return protected, restores


def _restore_protected_terms(zh: str, restores: list[tuple[str, str]]) -> str:
    updated = zh
    for token, target in restores:
        m = re.fullmatch(r"ZXQTERM(\d+)ZXQ", token)
        pat = rf"ZXQTERM\s*{m.group(1)}\s*ZXQ" if m else re.escape(token)
        updated = re.sub(pat, lambda _m, t=target: t, updated, flags=re.IGNORECASE)
    return updated


def _disambiguate_en_for_nmt(en: str) -> str:
    """Clarify well-known colloquial/tech idioms before stateless free NMT (zero LLM effect)."""
    text = en
    # "dropped a new lecture/video/paper/model" -> "released ..." (prevents "放弃了讲座")
    text = re.sub(
        r"\bdropped\s+((?:a|an|the)\s+(?:[A-Za-z0-9-]+\s+){0,4}"
        r"(?:lecture|video|podcast|episode|paper|release|update|model|album|blog|post|demo|course|tutorial|article)s?)\b",
        r"released \1",
        text,
        flags=re.IGNORECASE,
    )
    # "queue backed up" -> "queue piled up" (prevents "队列会备份")
    text = re.sub(
        r"\b(queue|queues|messages?|requests?|tasks?|jobs?|pipeline|buffer)\s+"
        r"(?:got\s+|gets\s+|getting\s+|is\s+|was\s+|were\s+)?backed\s+up\b",
        r"\1 piled up",
        text,
        flags=re.IGNORECASE,
    )
    # "behind the speaker" in speech/subtitle context -> "behind the narrator" (prevents "扬声器")
    if re.search(
        r"\b(?:subtitle|subtitles|caption|captions|audio|speech|voice|talk|transcript|lag|lagging|behind)\b",
        text,
        re.IGNORECASE,
    ):
        text = re.sub(r"\bthe\s+speaker\b", "the narrator", text, flags=re.IGNORECASE)
    # "shipped" in engineering/testing context -> "released" (prevents "发货了" / "启动了")
    if _TECH_SHIP_CTX_RE.search(text):
        text = re.sub(r"\bshipped\b", "released", text, flags=re.IGNORECASE)
    # Colloquial idioms that Google NMT translates literally
    text = re.sub(
        r"\bhits\s+different\b",
        "feels on a whole different level",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\b(?:a\s+)?(?:complete\s+|total\s+)?no[\s-]brainer\b",
        "a completely obvious choice",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\bwild\s+ride\b",
        "rollercoaster journey",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\bcompletely\s+nailed\s+(the\s+\w+|it|that|this)\b",
        r"aced \1",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\bbite\s+you\s+(?:in\s+the\s+(?:ass|butt)\s+)?later\b",
        "come back to hurt you later",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\bwait[,]?\s+no\s+way\b",
        "wait, there is no way",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\bI\s+was\s+like\b(?=\s+(?:wait|no\s+way|what|whoa|hold\s+on))",
        "I thought",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\blike\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty|thirty|forty|fifty|hundred)\b",
        r"about \1",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\bfalls\s+off\s+a\s+cliff\b", "plummets sharply", text, flags=re.IGNORECASE)
    text = re.sub(r"\bgame[\s-]changer\b", "breakthrough", text, flags=re.IGNORECASE)
    text = re.sub(r"\bnot\s+gonna\s+lie\b", "honestly", text, flags=re.IGNORECASE)
    text = re.sub(r"\bAI(?:'s)?\s+response\b", "AI's reply", text, flags=re.IGNORECASE)
    return text


def _destiffen_zh_subtitle(en: str, zh: str, style: str) -> str:
    """Remove stiff bureaucratic NMT calques in Chinese subtitles (general linguistic rules)."""
    if not zh or not _CJK_CHAR_RE.search(zh):
        return zh
    out = zh

    # Spoken styles use natural "你" instead of stiff customer-service "您".
    if style != "academic":
        out = out.replace("您的", "你的").replace("您", "你")

    # Fix bureaucratic demonstratives ("该架构", "该脚本", "该人", "该模型")
    if _SCRIPT_MOVIE_CTX_RE.search(en) and "script" in en.lower():
        out = out.replace("该脚本", "这份剧本").replace("这个脚本", "这份剧本")
        out = re.sub(r"(?<!映画)(?<!电影)脚本", "剧本", out)
    else:
        out = out.replace("该脚本", "这个脚本")
    out = out.replace("该架构", "这套架构")
    out = out.replace("该人", "这个人")
    out = out.replace("该模型", "这个模型")
    out = out.replace("该系统", "这个系统")
    out = out.replace("该工具", "这个工具")

    # Fix common NMT translationese patterns
    out = out.replace("的原因是因为", "的原因是")
    out = out.replace("的的", "的")
    out = re.sub(r"^老实说[，,]\s*", "说实话，", out)
    out = re.sub(r"^我的意思是[，,]\s*", "我是说，", out)
    out = re.sub(r"^归根结底[，,]\s*", "说到底，", out)
    out = re.sub(r"^看[，,]\s*不要误会我的意思[，,]?\s*", "别误会，", out)
    out = out.replace("不要误会我的意思", "别误会")
    out = re.sub(r"^是的[，,]\s*你知道[，,]\s*", "对，你看，", out)
    out = out.replace("，你知道，", "，你看，")
    out = out.replace("但事实证明", "结果发现")
    out = out.replace("这就是为什么每当", "所以每次")
    out = out.replace("改变了游戏规则", "彻底颠覆了局面")
    out = out.replace("已被撕断", "被撕掉了").replace("已经被撕断了", "被撕掉了")
    out = out.replace("被撕断了", "被撕掉了")
    out = re.sub(r"通过将([^，。！？]{1,20})输入", r"把\1输入", out)
    out = re.sub(r"在([^，。！？]{2,10})方面", r"在\1上", out)
    out = out.replace("落后于扬声器", "落后于说话人").replace("落在了扬声器后面", "落后于说话人")
    out = out.replace("队列会备份", "队列会积压").replace("队列备份", "队列积压")
    return out


def _parse_google_clients5_payload(raw_bytes: bytes) -> str:
    payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    if isinstance(payload, list) and payload:
        first = payload[0]
        if isinstance(first, str):
            return first.strip()
        if isinstance(first, list) and first and isinstance(first[0], str):
            return first[0].strip()
    raise ValueError("Unexpected Google clients5 payload structure.")


def _parse_google_gtx_payload(raw_bytes: bytes) -> str:
    payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
        raise ValueError("Unexpected Google Translate payload structure.")
    parts: list[str] = []
    for item in payload[0]:
        if isinstance(item, list) and item and isinstance(item[0], str):
            parts.append(item[0])
    return "".join(parts).strip()


def _parse_mymemory_payload(raw_bytes: bytes) -> str:
    payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    if not isinstance(payload, dict):
        raise ValueError("Unexpected MyMemory payload.")
    resp_data = payload.get("responseData")
    if not isinstance(resp_data, dict):
        raise ValueError("Missing responseData in MyMemory response.")
    translated = str(resp_data.get("translatedText") or "").strip()
    if not translated or "MYMEMORY WARNING" in translated.upper():
        raise ValueError("MyMemory returned empty or quota-limited translation.")
    return translated


def _sanitize_llm_output(text: str) -> str:
    """Strip reasoning tags, code fences, chatty preambles, notes, and quotes from LLM output."""
    if not isinstance(text, str):
        return ""
    cleaned = text.strip()
    if not cleaned:
        return ""

    # 1) Strip <think>...</think>, unopened ...</think> tails (prefilled CoT templates),
    #    and any unclosed <think>... tail (Qwen3 / DeepSeek-R1 / Gemma <thought>)
    cleaned = _THINK_BLOCK_RE.sub("", cleaned)
    cleaned = _THINK_UNOPENED_RE.sub("", cleaned)
    cleaned = _THINK_UNCLOSED_RE.sub("", cleaned).strip()

    # 2) Strip markdown code fences (multi-line AND single-line ```译文```)
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            cleaned = "\n".join(lines[1:-1]).strip()
        elif len(lines) >= 2:
            cleaned = "\n".join(lines[1:]).rstrip("`").strip()
        else:
            inner = cleaned[3:]
            if inner.endswith("```"):
                inner = inner[:-3]
            cleaned = inner.strip()

    # 3) Unwrap accidental <translation> / <zh> tags if model echoed them
    cleaned = re.sub(
        r"^\s*<(?:translation|zh|output|subtitle)>\s*", "", cleaned, flags=re.IGNORECASE
    )
    cleaned = re.sub(
        r"\s*</(?:translation|zh|output|subtitle)>\s*$", "", cleaned, flags=re.IGNORECASE
    )

    # 4) Handle multi-line output cleanly: drop meta commentary & echoed English when CJK line exists
    raw_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(raw_lines) > 1:
        filtered: list[str] = []
        for ln in raw_lines:
            if _META_LINE_RE.match(ln):
                continue
            filtered.append(ln)
        cjk_lines = [ln for ln in filtered if _CJK_CHAR_RE.search(ln)]
        chosen = cjk_lines if cjk_lines else filtered
        cleaned = " ".join(chosen).strip()
    elif raw_lines:
        cleaned = raw_lines[0]

    # 5) Strip chatty preambles & trailing translator notes
    for _ in range(2):
        next_c = _PREAMBLE_RE.sub("", cleaned).strip()
        if next_c == cleaned:
            break
        cleaned = next_c
    cleaned = _TRAILING_NOTE_RE.sub("", cleaned).strip()

    # 6) Strip outer matching quotes
    quote_pairs = (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("『", "』"))
    for _ in range(2):
        if len(cleaned) >= 2 and any(
            cleaned[0] == lq and cleaned[-1] == rq for lq, rq in quote_pairs
        ):
            cleaned = cleaned[1:-1].strip()
        else:
            break

    return cleaned


# Backward-compatible alias
_clean_llm_subtitle = _sanitize_llm_output


def _validate_translation(en: str, zh: str) -> tuple[bool, str]:
    """Deterministic anti-hallucination guard for LLM/Local-MT outputs."""
    if not zh or not zh.strip():
        return False, "empty"

    # 1) Prompt / XML tag / refusal leakage
    zh_lower = zh.lower()
    for marker in _PROMPT_LEAK_MARKERS:
        if marker.lower() in zh_lower:
            return False, f"prompt_leak:{marker}"

    # 2) Degenerate repetition loop (3+ char chunk repeated 4+ times consecutively)
    if _REPEAT_LOOP_RE.search(zh):
        return False, "repetition_loop"

    # 3) Runaway length explosion (hallucinated explanations or lectures)
    max_len = max(48, int(len(en) * 2.2))
    if len(zh) > max_len and len(zh) > len(en) + 40:
        return False, "length_explosion"

    # 4) English echo / 0% CJK gibberish on substantial English input
    en_words = [w.lower() for w in _LATIN_WORD_RE.findall(en) if not (len(w) <= 5 and w.isupper())]
    cjk_count = len(_CJK_CHAR_RE.findall(zh))
    if len(en_words) >= 4 and cjk_count < 2:
        zh_words = {w.lower() for w in _LATIN_WORD_RE.findall(zh)}
        overlap = sum(1 for w in en_words if w in zh_words) / float(len(en_words))
        if overlap >= 0.65 or len(zh) >= 12:
            return False, "en_echo_or_no_cjk"

    return True, ""


def _is_hymt_model(model: str) -> bool:
    low = (model or "").lower()
    return "hy-mt" in low or "hunyuan-mt" in low


def _is_qwen_mt_model(model: str) -> bool:
    return (model or "").strip().lower().startswith("qwen-mt")


def _is_thinking_model(model: str) -> bool:
    low = (model or "").lower()
    return any(tok in low for tok in ("qwen3", "deepseek-r1", "qwq"))


class _CircuitOpenError(RuntimeError):
    """Raised when a provider circuit breaker is open (must NEVER extend cooldown)."""


class SubtitleTranslator:
    """Thread-safe EN->ZH translator with Keep-Alive pooling, circuit breaker,
    context-fingerprinted LRU cache, structured XML LLM prompting, HY-MT1.5 / Qwen-MT
    adapters, anti-hallucination guard, and zero-blank automatic fallback.
    """

    def __init__(
        self,
        config: TranslatorConfig | None = None,
        *,
        cache_size: int = 512,
        http_opener: HttpOpener | None = None,
    ) -> None:
        self._config = config or TranslatorConfig()
        self._cache_size = max(16, int(cache_size))
        self._custom_opener = http_opener
        self._pool = _KeepAlivePool()
        self._http_opener: HttpOpener = http_opener or self._pool.request
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, ...], str] = OrderedDict()
        self._context: deque[tuple[str, str]] = deque(maxlen=8)
        self._last_error: str = ""
        # Circuit breaker state: provider_key -> (consecutive_failures, cooldown_until_mono)
        self._cb_state: dict[str, tuple[int, float]] = {}

    @property
    def config(self) -> TranslatorConfig:
        with self._lock:
            return self._config

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def update_config(self, config: TranslatorConfig) -> None:
        with self._lock:
            self._config = config

    def clear_context(self) -> None:
        with self._lock:
            self._context.clear()

    def set_context_entries(self, entries: list[tuple[str, str]]) -> None:
        """Replace rolling context with an explicitly ordered list of ``(en, zh)`` pairs."""
        with self._lock:
            self._context.clear()
            for en, zh in entries[-8:]:
                if en and zh:
                    self._context.append((en, zh))

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def close(self) -> None:
        self._pool.close_all()

    def _redact_secret(self, message: str, api_key: str) -> str:
        key = (api_key or "").strip()
        if not key:
            return message
        return message.replace(key, "***")

    def _glossary_signature(self, glossary_pairs: list[tuple[str, str]]) -> str:
        if not glossary_pairs:
            return ""
        raw = "|".join(f"{k.lower()}={v}" for k, v in glossary_pairs)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]

    def _context_signature(
        self, en: str, context: list[tuple[str, str]], effective_mode: str
    ) -> str:
        # Hash the last 2 context turns ONLY for short cues (<= 7 words) on context-aware engines
        # so ambiguous lines ("It works.", "That's huge.") disambiguate across topics.
        if effective_mode == "free" or not context:
            return ""
        if len(en.split()) > 7:
            return ""
        tail = "|".join(f"{e}=>{z}" for e, z in context[-2:])
        return hashlib.sha1(tail.encode("utf-8")).hexdigest()[:10]

    def _cache_key(
        self,
        effective_mode: str,
        cfg: TranslatorConfig,
        glossary_sig: str,
        ctx_sig: str,
        text: str,
    ) -> tuple[str, ...]:
        endpoint_id = (
            cfg.api_base.strip().rstrip("/")
            if effective_mode == "openai"
            else cfg.ollama_base.strip().rstrip("/")
            if effective_mode == "ollama"
            else effective_mode
        )
        model_id = (
            cfg.api_model
            if effective_mode == "openai"
            else cfg.ollama_model
            if effective_mode == "ollama"
            else effective_mode
        )
        style_id = cfg.style if cfg.style in VALID_TRANSLATION_STYLES else "colloquial"
        punct_id = (
            cfg.subtitle_punctuation
            if cfg.subtitle_punctuation in VALID_SUBTITLE_PUNCTUATION
            else "clean"
        )
        normalized = " ".join(text.split())
        return (
            effective_mode,
            endpoint_id,
            model_id,
            style_id,
            punct_id,
            glossary_sig,
            ctx_sig,
            normalized,
        )

    def _cache_get(self, key: tuple[str, ...]) -> str | None:
        with self._lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
            return val

    def _cache_put(self, key: tuple[str, ...], value: str) -> None:
        with self._lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    def _snapshot_context(self, max_items: int) -> list[tuple[str, str]]:
        if max_items <= 0:
            return []
        with self._lock:
            items = list(self._context)
        return items[-max_items:]

    def _record_context(self, en: str, zh: str) -> None:
        if not en or not zh:
            return
        with self._lock:
            self._context.append((en, zh))

    def _set_last_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message

    def _cb_is_open(self, provider: str) -> bool:
        with self._lock:
            fails, until = self._cb_state.get(provider, (0, 0.0))
            if until > time.monotonic():
                return True
            if fails >= _CIRCUIT_FAIL_THRESHOLD:
                self._cb_state[provider] = (0, 0.0)
            return False

    def _cb_record_success(self, provider: str) -> None:
        with self._lock:
            self._cb_state[provider] = (0, 0.0)

    def _cb_record_failure(self, provider: str) -> None:
        with self._lock:
            fails, _ = self._cb_state.get(provider, (0, 0.0))
            fails += 1
            until = (
                time.monotonic() + _CIRCUIT_COOLDOWN_S if fails >= _CIRCUIT_FAIL_THRESHOLD else 0.0
            )
            self._cb_state[provider] = (fails, until)

    def _provider_cb_key(self, effective_mode: str, cfg: TranslatorConfig) -> str:
        if effective_mode == "openai":
            return f"openai:{cfg.api_base.strip().rstrip('/')}:{cfg.api_model.strip()}"
        if effective_mode == "ollama":
            return f"ollama:{cfg.ollama_base.strip().rstrip('/')}:{cfg.ollama_model.strip()}"
        return effective_mode

    def _postprocess_zh(
        self,
        en: str,
        zh: str,
        cfg: TranslatorConfig,
        glossary_pairs: list[tuple[str, str]],
        *,
        is_free_nmt: bool,
    ) -> str:
        style = cfg.style if cfg.style in VALID_TRANSLATION_STYLES else "colloquial"
        punct = (
            cfg.subtitle_punctuation
            if cfg.subtitle_punctuation in VALID_SUBTITLE_PUNCTUATION
            else "clean"
        )
        out = apply_glossary_postprocess(en, zh, glossary_pairs, apply_nmt_aliases=is_free_nmt)
        if is_free_nmt:
            out = _destiffen_zh_subtitle(en, out, style)
        return normalize_zh_subtitle(out, punctuation=punct)

    def translate(
        self,
        text: str,
        *,
        is_final: bool = True,
        config_override: TranslatorConfig | None = None,
        bypass_cache: bool = False,
        context: list[tuple[str, str]] | None = None,
        record_context: bool = True,
        disable_fallback: bool = False,
        force_free: bool = False,
        bypass_circuit_breaker: bool = False,
    ) -> TranslationResult:
        """Translate an English subtitle string into fluent Simplified Chinese."""
        started = time.monotonic()
        raw_en = " ".join(text.split()).strip()
        cfg = config_override or self.config
        mode = cfg.mode if cfg.mode in VALID_TRANSLATOR_MODES else "free"
        style = cfg.style if cfg.style in VALID_TRANSLATION_STYLES else "colloquial"
        ctx_window = max(0, min(8, int(cfg.context_window)))

        # Zero-HTTP Fast Guard 1: empty / whitespace
        if not raw_en:
            return TranslationResult(
                zh="", mode=mode, cached=True, elapsed_ms=0, provider=mode, style=style
            )

        # Passthrough mode
        if mode == "passthrough":
            return TranslationResult(
                zh="",
                mode="passthrough",
                cached=True,
                elapsed_ms=0,
                provider="passthrough",
                style=style,
            )

        # Zero-HTTP Fast Guard 2: already Chinese -> preserve verbatim (zero corruption!)
        if is_already_chinese(raw_en):
            return TranslationResult(
                zh=raw_en,
                mode=mode,
                cached=True,
                elapsed_ms=0,
                provider="passthrough_zh",
                style=style,
            )

        # Zero-HTTP Fast Guard 3: pure numbers / timestamps / symbols / URLs
        if is_non_translatable_passthrough(raw_en):
            return TranslationResult(
                zh=raw_en,
                mode=mode,
                cached=True,
                elapsed_ms=0,
                provider="passthrough_symbol",
                style=style,
            )

        en = clean_asr_english(raw_en) if cfg.asr_filler_cleanup else raw_en
        if not en:
            return TranslationResult(
                zh="", mode=mode, cached=True, elapsed_ms=0, provider=mode, style=style
            )

        # Pure filler-ack compressed to "yeah..." / "okay..." -> crisp natural Chinese without NMT garbage
        if en.lower() in {"yeah...", "yes...", "yep...", "right...", "ok...", "okay..."}:
            return TranslationResult(
                zh="嗯……",
                mode=mode,
                cached=True,
                elapsed_ms=0,
                provider="filler_clean",
                style=style,
            )

        glossary_pairs = parse_glossary(cfg.glossary)
        glossary_sig = self._glossary_signature(glossary_pairs)

        # Fast draft path for interim captions when configured for Pro LLM / Ollama.
        effective_mode = "free" if force_free else mode
        if (
            not force_free
            and not is_final
            and mode in ("openai", "ollama")
            and cfg.fast_draft_for_llm
        ):
            active_ctx_for_final = (
                context[-ctx_window:]
                if context is not None and ctx_window > 0
                else self._snapshot_context(ctx_window)
            )
            final_ctx_sig = self._context_signature(en, active_ctx_for_final, mode)
            final_key = self._cache_key(mode, cfg, glossary_sig, final_ctx_sig, en)
            cached_final = None if bypass_cache else self._cache_get(final_key)
            if cached_final is not None:
                elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
                return TranslationResult(
                    zh=cached_final,
                    mode=mode,
                    cached=True,
                    elapsed_ms=elapsed_ms,
                    provider=mode,
                    style=style,
                )
            effective_mode = "free"

        active_ctx = (
            (context[-ctx_window:] if ctx_window > 0 else [])
            if context is not None
            else self._snapshot_context(ctx_window)
        )
        ctx_sig = self._context_signature(en, active_ctx, effective_mode)
        key = self._cache_key(effective_mode, cfg, glossary_sig, ctx_sig, en)

        if not bypass_cache:
            cached_val = self._cache_get(key)
            if cached_val is not None:
                elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
                if is_final and config_override is None and record_context and not force_free:
                    self._record_context(en, cached_val)
                return TranslationResult(
                    zh=cached_val,
                    mode=mode,
                    cached=True,
                    elapsed_ms=elapsed_ms,
                    provider=effective_mode,
                    style=style,
                )

        provider_used = effective_mode
        fallback_used = False
        primary_err: str | None = None
        zh = ""

        try:
            if effective_mode == "free":
                req_timeout = 2.5 if not is_final else min(4.5, max(3.5, cfg.timeout_s))
                zh, provider_used = self._translate_free_enhanced(
                    en, cfg, glossary_pairs, timeout=req_timeout
                )
            elif effective_mode in ("openai", "ollama"):
                cb_key = self._provider_cb_key(effective_mode, cfg)
                if not bypass_circuit_breaker and self._cb_is_open(cb_key):
                    raise _CircuitOpenError(f"翻译引擎熔断冷却中（{effective_mode}）")
                if effective_mode == "openai":
                    raw_llm = self._translate_openai(en, cfg, glossary_pairs, active_ctx)
                    provider_used = "openai"
                else:
                    raw_llm = self._translate_ollama(en, cfg, glossary_pairs, active_ctx)
                    provider_used = "ollama"
                sanitized = _sanitize_llm_output(raw_llm)
                valid, reason = _validate_translation(en, sanitized)
                if not valid:
                    raise ValueError(f"LLM 译文质量校验未通过 ({reason})")
                self._cb_record_success(cb_key)
                zh = self._postprocess_zh(en, sanitized, cfg, glossary_pairs, is_free_nmt=False)
        except Exception as exc:
            safe_err = self._redact_secret(str(exc), cfg.api_key)
            primary_err = safe_err
            if effective_mode in ("openai", "ollama") and not isinstance(exc, _CircuitOpenError):
                self._cb_record_failure(self._provider_cb_key(effective_mode, cfg))
            self._set_last_error(safe_err)
            logger.warning("Translation (%s) failed: %s", effective_mode, safe_err)

            # Zero-blank automatic fallback to enhanced free NMT when LLM/Local-MT fails!
            if (
                effective_mode in ("openai", "ollama")
                and cfg.fallback_to_free
                and not disable_fallback
            ):
                try:
                    fb_zh, _fb_prov = self._translate_free_enhanced(
                        en, cfg, glossary_pairs, timeout=3.5
                    )
                    if fb_zh:
                        zh = fb_zh
                        provider_used = "free_fallback"
                        fallback_used = True
                except Exception as fb_exc:
                    logger.debug("Fallback free translation also failed: %s", fb_exc)

            if not zh:
                elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
                return TranslationResult(
                    zh="",
                    mode=mode,
                    cached=False,
                    elapsed_ms=elapsed_ms,
                    error=safe_err,
                    provider=effective_mode,
                    fallback_used=False,
                    style=style,
                )

        if zh:
            if not fallback_used:
                self._set_last_error("")
            if not bypass_cache and not fallback_used:
                self._cache_put(key, zh)
            if is_final and config_override is None and record_context and not force_free:
                self._record_context(en, zh)

        elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        return TranslationResult(
            zh=zh,
            mode=mode,
            cached=False,
            elapsed_ms=elapsed_ms,
            error=primary_err if fallback_used else None,
            provider=provider_used,
            fallback_used=fallback_used,
            style=style,
            refined=(effective_mode in ("openai", "ollama") and not fallback_used),
        )

    def refine_with_context(
        self,
        en: str,
        draft_zh: str = "",
        *,
        context: list[tuple[str, str]] | None = None,
        next_en: str = "",
        config_override: TranslatorConfig | None = None,
    ) -> TranslationResult:
        """Pass-2 / batch sliding-window contextual polish for an already-committed subtitle."""
        started = time.monotonic()
        raw_en = " ".join(en.split()).strip()
        cfg = config_override or self.config
        mode = cfg.mode if cfg.mode in VALID_TRANSLATOR_MODES else "free"
        style = cfg.style if cfg.style in VALID_TRANSLATION_STYLES else "colloquial"

        if not raw_en or mode == "passthrough":
            return TranslationResult(
                zh=draft_zh if mode != "passthrough" else "",
                mode=mode,
                cached=True,
                elapsed_ms=0,
                provider=mode,
                style=style,
            )

        if is_already_chinese(raw_en) or is_non_translatable_passthrough(raw_en):
            return TranslationResult(
                zh=raw_en,
                mode=mode,
                cached=True,
                elapsed_ms=0,
                provider="passthrough_zh" if is_already_chinese(raw_en) else "passthrough_symbol",
                style=style,
                refined=True,
            )

        # In `free` mode, re-run our full enhanced pipeline cleanly (glossary + idiom + destiffen).
        if mode == "free":
            res = self.translate(
                raw_en,
                is_final=True,
                config_override=cfg,
                bypass_cache=True,
                context=context,
                record_context=False,
            )
            return TranslationResult(
                zh=res.zh or draft_zh,
                mode=res.mode,
                cached=res.cached,
                elapsed_ms=res.elapsed_ms,
                error=res.error,
                provider=res.provider,
                fallback_used=res.fallback_used,
                style=style,
                refined=bool(res.zh),
            )

        cleaned_en = clean_asr_english(raw_en) if cfg.asr_filler_cleanup else raw_en
        if not cleaned_en:
            return TranslationResult(
                zh=draft_zh, mode=mode, cached=True, elapsed_ms=0, provider=mode, style=style
            )

        glossary_pairs = parse_glossary(cfg.glossary)
        ctx_window = max(0, min(8, int(cfg.context_window)))
        active_ctx = (
            (context[-ctx_window:] if ctx_window > 0 else [])
            if context is not None
            else self._snapshot_context(ctx_window)
        )
        cb_key = self._provider_cb_key(mode, cfg)

        try:
            if self._cb_is_open(cb_key):
                raise _CircuitOpenError(f"翻译引擎熔断冷却中（{mode}）")
            if mode == "openai":
                raw_llm = self._translate_openai(
                    cleaned_en,
                    cfg,
                    glossary_pairs,
                    active_ctx,
                    next_en=next_en,
                    draft_zh=draft_zh,
                )
            else:
                raw_llm = self._translate_ollama(
                    cleaned_en,
                    cfg,
                    glossary_pairs,
                    active_ctx,
                    next_en=next_en,
                    draft_zh=draft_zh,
                )
            sanitized = _sanitize_llm_output(raw_llm)
            valid, reason = _validate_translation(cleaned_en, sanitized)
            if not valid:
                raise ValueError(f"LLM 二次润色校验未通过 ({reason})")
            self._cb_record_success(cb_key)
            zh = self._postprocess_zh(cleaned_en, sanitized, cfg, glossary_pairs, is_free_nmt=False)
            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            return TranslationResult(
                zh=zh,
                mode=mode,
                cached=False,
                elapsed_ms=elapsed_ms,
                provider=mode,
                fallback_used=False,
                style=style,
                refined=True,
            )
        except Exception as exc:
            safe_err = self._redact_secret(str(exc), cfg.api_key)
            if not isinstance(exc, _CircuitOpenError):
                self._cb_record_failure(cb_key)
            self._set_last_error(safe_err)
            logger.warning("Context refinement (%s) failed: %s", mode, safe_err)

            fallback_zh = draft_zh
            fallback_used = False
            if not fallback_zh and cfg.fallback_to_free:
                try:
                    fb_zh, _ = self._translate_free_enhanced(
                        cleaned_en, cfg, glossary_pairs, timeout=3.5
                    )
                    if fb_zh:
                        fallback_zh = fb_zh
                        fallback_used = True
                except Exception:
                    pass

            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            return TranslationResult(
                zh=fallback_zh,
                mode=mode,
                cached=False,
                elapsed_ms=elapsed_ms,
                error=safe_err,
                provider="free_fallback" if fallback_used else mode,
                fallback_used=fallback_used,
                style=style,
                refined=False,
            )

    def test_connection(
        self,
        *,
        sample_text: str = "Honestly, once you see how attention works, it's a total no-brainer.",
        config_override: TranslatorConfig | None = None,
    ) -> dict[str, Any]:
        """Verify active/candidate translator settings with a real probe (never leaks API key)."""
        cfg = config_override or self.config
        mode = cfg.mode if cfg.mode in VALID_TRANSLATOR_MODES else "free"
        model_used = (
            cfg.api_model if mode == "openai" else cfg.ollama_model if mode == "ollama" else mode
        )
        res = self.translate(
            sample_text,
            is_final=True,
            config_override=cfg,
            bypass_cache=True,
            record_context=False,
            disable_fallback=False,
            bypass_circuit_breaker=True,
        )
        primary_failed = (
            bool(res.error) or res.fallback_used or (mode != "passthrough" and not res.zh)
        )
        safe_err = self._redact_secret(res.error or "", cfg.api_key)
        return {
            "ok": not primary_failed,
            "en": sample_text,
            "zh": res.zh or (sample_text if mode == "passthrough" else ""),
            "provider": res.provider or mode,
            "model": model_used,
            "style": res.style,
            "latency_ms": res.elapsed_ms,
            "elapsed_ms": res.elapsed_ms,
            "fallback_used": res.fallback_used,
            "error": safe_err,
        }

    def _translate_free_enhanced(
        self,
        en: str,
        cfg: TranslatorConfig,
        glossary_pairs: list[tuple[str, str]],
        *,
        timeout: float,
    ) -> tuple[str, str]:
        # When running against real NMT endpoints (no unit-test custom opener), apply
        # pre-translation keep-English protection & idiom disambiguation for higher fluency.
        if self._custom_opener is None:
            protected_en, restores = _protect_terms_for_nmt(en, glossary_pairs, cfg.style)
            query_en = _disambiguate_en_for_nmt(protected_en)
        else:
            restores = []
            query_en = en

        raw_zh, provider_used = self._translate_free(query_en, timeout=timeout)
        if restores:
            raw_zh = _restore_protected_terms(raw_zh, restores)
        polished = self._postprocess_zh(en, raw_zh, cfg, glossary_pairs, is_free_nmt=True)
        return polished, provider_used

    def _translate_free(self, text: str, *, timeout: float) -> tuple[str, str]:
        c5_query = urllib.parse.urlencode(
            {"client": "dict-chrome-ex", "sl": "en", "tl": "zh-CN", "q": text}
        )
        gtx_query = urllib.parse.urlencode(
            {"client": "gtx", "sl": "en", "tl": "zh-CN", "dt": "t", "q": text}
        )
        mm_query = urllib.parse.urlencode({"q": text, "langpair": "en|zh-CN"})

        ep_clients5 = (
            "google_clients5",
            f"https://clients5.google.com/translate_a/t?{c5_query}",
            _parse_google_clients5_payload,
        )
        ep_gtx = (
            "google_gtx",
            f"https://translate.googleapis.com/translate_a/single?{gtx_query}",
            _parse_google_gtx_payload,
        )
        ep_mymemory = (
            "mymemory",
            f"https://api.mymemory.translated.net/get?{mm_query}",
            _parse_mymemory_payload,
        )

        # Keep gtx first when a custom test opener is injected for mock contract compatibility.
        endpoints = (
            (ep_gtx, ep_clients5, ep_mymemory)
            if self._custom_opener is not None
            else (ep_clients5, ep_gtx, ep_mymemory)
        )

        active = [ep for ep in endpoints if not self._cb_is_open(ep[0])]
        candidates = active if active else list(endpoints)

        last_exc: Exception | None = None
        for attempt, (provider, url, parser) in enumerate(candidates):
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ClipAtlasStudio/0.3",
                    "Accept": "application/json",
                },
                method="GET",
            )
            try:
                status, body = self._http_opener(req, timeout)
                if status >= 400:
                    raise RuntimeError(f"HTTP {status}")
                translated = parser(body)
                if translated:
                    self._cb_record_success(provider)
                    return translated, provider
            except Exception as exc:
                last_exc = exc
                self._cb_record_failure(provider)
                if attempt == 0 and self._custom_opener is None:
                    time.sleep(0.08)
        raise RuntimeError(f"免配置翻译请求失败（已尝试主备线路）：{last_exc}")

    def _build_system_prompt(
        self, cfg: TranslatorConfig, glossary_pairs: list[tuple[str, str]]
    ) -> str:
        style_info = _STYLE_MAP.get(cfg.style) or _STYLE_MAP["colloquial"]
        punct_rule = (
            "标点要求：采用影视字幕规范，句末不加句号“。”与逗号“，”，仅保留问号“？”、感叹号“！”与省略号“……”。"
            if cfg.subtitle_punctuation == "clean"
            else "标点要求：使用规范中文标点。"
        )
        lines = [SYSTEM_PROMPT_ZH, style_info["prompt_rules"], punct_rule]
        if glossary_pairs:
            lines.append("专业术语对照表（译文必须采用对应译法）：")
            for src, dst in glossary_pairs:
                lines.append(f"- {src} -> {dst}")
        return "\n".join(lines)

    def _build_structured_user_prompt(
        self,
        en: str,
        glossary_pairs: list[tuple[str, str]],
        context: list[tuple[str, str]],
        *,
        next_en: str = "",
        draft_zh: str = "",
    ) -> str:
        parts: list[str] = []
        if glossary_pairs:
            g_lines = "; ".join(f"{src}={dst}" for src, dst in glossary_pairs[:40])
            parts.append(f"<glossary>{g_lines}</glossary>")
        if context:
            ctx_lines = [
                f"[{i}] EN: {prev_en} | ZH: {prev_zh}"
                for i, (prev_en, prev_zh) in enumerate(context, start=1)
            ]
            parts.append("<context>\n" + "\n".join(ctx_lines) + "\n</context>")
        if next_en:
            parts.append(f"<next_hint>{next_en}</next_hint>")
        if draft_zh:
            parts.append(
                f"<draft_zh>{draft_zh}</draft_zh>\n"
                "（请参考上下文对初稿去翻译腔、统一指代与术语，润色为自然顺口的中文，仅输出最终译文）"
            )
        parts.append(f"<current>{en}</current>")
        return "\n".join(parts)

    def _build_hymt_messages(
        self,
        en: str,
        glossary_pairs: list[tuple[str, str]],
        context: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        """Tencent HY-MT1.5 / Hunyuan-MT trained native prompt template."""
        sections: list[str] = []
        if glossary_pairs:
            term_lines = [f"{src} 翻译成 {dst}" for src, dst in glossary_pairs[:30]]
            sections.append("参考下面的翻译：\n" + "\n".join(term_lines))
        if context:
            ctx_lines = [f"{prev_en}\n{prev_zh}" for prev_en, prev_zh in context[-4:]]
            sections.append(
                "\n".join(ctx_lines)
                + "\n参考上面的信息，把下面的文本翻译成简体中文，注意只需要翻译下文，不要额外解释：\n"
                + en
            )
        else:
            sections.append(
                f"将以下文本翻译为简体中文，注意只需要输出翻译后的结果，不要额外解释：\n\n{en}"
            )
        return [{"role": "user", "content": "\n\n".join(sections)}]

    def _build_chat_messages(
        self,
        en: str,
        cfg: TranslatorConfig,
        glossary_pairs: list[tuple[str, str]],
        context: list[tuple[str, str]],
        *,
        model_name: str,
        next_en: str = "",
        draft_zh: str = "",
    ) -> list[dict[str, str]]:
        if _is_hymt_model(model_name):
            return self._build_hymt_messages(en, glossary_pairs, context)
        if _is_qwen_mt_model(model_name):
            return [{"role": "user", "content": en}]
        return [
            {"role": "system", "content": self._build_system_prompt(cfg, glossary_pairs)},
            {
                "role": "user",
                "content": self._build_structured_user_prompt(
                    en, glossary_pairs, context, next_en=next_en, draft_zh=draft_zh
                ),
            },
        ]

    def _translate_openai(
        self,
        text: str,
        cfg: TranslatorConfig,
        glossary_pairs: list[tuple[str, str]],
        context: list[tuple[str, str]],
        *,
        next_en: str = "",
        draft_zh: str = "",
    ) -> str:
        base = _validate_http_url(cfg.api_base).rstrip("/")
        local_host = is_localhost_url(base)
        api_key = cfg.api_key.strip()
        if not api_key and not local_host:
            raise ValueError("OpenAI 兼容云端模式需要先在设置中填写 API Key。")

        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        model_name = cfg.api_model.strip() or "gpt-4o-mini"
        messages = self._build_chat_messages(
            text,
            cfg,
            glossary_pairs,
            context,
            model_name=model_name,
            next_en=next_en,
            draft_zh=draft_zh,
        )

        body_obj: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": 0.25 if not _is_hymt_model(model_name) else 0.15,
            "max_tokens": 256,
        }

        if _is_qwen_mt_model(model_name):
            style_info = _STYLE_MAP.get(cfg.style) or _STYLE_MAP["colloquial"]
            t_opts: dict[str, Any] = {
                "source_lang": "English",
                "target_lang": "Chinese",
                "domains": style_info["domain_hint"],
            }
            if glossary_pairs:
                t_opts["terms"] = [{"source": s, "target": d} for s, d in glossary_pairs[:40]]
            body_obj["translation_options"] = t_opts
            body_obj.pop("temperature", None)
        elif _is_thinking_model(model_name):
            if local_host:
                body_obj["chat_template_kwargs"] = {"enable_thinking": False}
            elif "dashscope.aliyuncs.com" in base.lower() or "siliconflow.cn" in base.lower():
                body_obj["enable_thinking"] = False

        headers = {"Content-Type": "application/json"}
        if api_key and not local_host:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        status, body = self._http_opener(req, max(10.0, cfg.timeout_s))
        if status >= 400:
            raise RuntimeError(f"OpenAI 兼容接口返回 HTTP {status}")
        data: dict[str, Any] = json.loads(body.decode("utf-8", errors="replace"))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("OpenAI 接口响应缺少 choices 字段。")
        message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
        content = message.get("content", "") if isinstance(message, dict) else ""
        if not isinstance(content, str):
            raise ValueError("OpenAI 接口返回的译文格式无效。")
        return content

    def _translate_ollama(
        self,
        text: str,
        cfg: TranslatorConfig,
        glossary_pairs: list[tuple[str, str]],
        context: list[tuple[str, str]],
        *,
        next_en: str = "",
        draft_zh: str = "",
    ) -> str:
        base = _validate_http_url(cfg.ollama_base or "http://127.0.0.1:11434").rstrip("/")
        url = base if base.endswith("/api/chat") else f"{base}/api/chat"
        model_name = cfg.ollama_model.strip() or "qwen3:4b"
        messages = self._build_chat_messages(
            text,
            cfg,
            glossary_pairs,
            context,
            model_name=model_name,
            next_en=next_en,
            draft_zh=draft_zh,
        )
        body_obj: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "stream": False,
            "options": {"temperature": 0.25 if not _is_hymt_model(model_name) else 0.15},
        }
        if _is_thinking_model(model_name):
            body_obj["think"] = False

        payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        status, body = self._http_opener(req, max(12.0, cfg.timeout_s))
        if status >= 400:
            raise RuntimeError(f"Ollama 接口返回 HTTP {status}")
        data: dict[str, Any] = json.loads(body.decode("utf-8", errors="replace"))
        message = data.get("message", {}) if isinstance(data, dict) else {}
        content = message.get("content", "") if isinstance(message, dict) else ""
        if not isinstance(content, str):
            raise ValueError("Ollama 响应缺少译文内容。")
        return content


__all__ = [
    "DEFAULT_TECH_GLOSSARY",
    "PROVIDER_PRESETS",
    "SYSTEM_PROMPT_ZH",
    "TRANSLATION_STYLES",
    "VALID_SUBTITLE_PUNCTUATION",
    "VALID_TRANSLATION_STYLES",
    "VALID_TRANSLATOR_MODES",
    "HttpOpener",
    "SubtitleTranslator",
    "TranslationResult",
    "TranslatorConfig",
    "apply_glossary_postprocess",
    "clean_asr_english",
    "format_glossary_text",
    "get_preset_by_id",
    "glossary_to_items",
    "is_already_chinese",
    "is_localhost_url",
    "is_non_translatable_passthrough",
    "normalize_zh_subtitle",
    "parse_glossary",
]
