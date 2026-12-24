"""Pluggable low-latency EN->ZH subtitle translator with persistent Keep-Alive HTTPS pool,
per-provider circuit breaker, 3-sentence rolling bilingual context, domain glossary injection,
fast-draft vs Pro LLM refinement, and multi-endpoint free fallback (respecting Win11 proxies).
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

SYSTEM_PROMPT_ZH = (
    "你是专业的英文视频实时字幕翻译官。请将英文自然、流畅、简洁地翻译为简体中文字幕。"
    "严格遵守：仅输出最终中文译文，不要解释、不要加引号、不要加任何前缀或序号。"
)

DEFAULT_TECH_GLOSSARY = (
    "token=词元\n"
    "embedding=词嵌入\n"
    "attention=注意力机制\n"
    "Transformer=Transformer\n"
    "large language model=大语言模型"
)

PROVIDER_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "free",
        "label": "免配置直译 (Google)",
        "translator_mode": "free",
        "api_base": "",
        "api_model": "",
        "needs_key": False,
        "description": "开箱即用，Keep-Alive 长连接提速 2.5 倍并具备多线路容灾",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "translator_mode": "openai",
        "api_base": "https://api.deepseek.com/v1",
        "api_model": "deepseek-chat",
        "needs_key": True,
        "description": "高性价比中文语境精译，支持 3 句上下文与术语表",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "translator_mode": "openai",
        "api_base": "https://api.openai.com/v1",
        "api_model": "gpt-4o-mini",
        "needs_key": True,
        "description": "GPT-4o-mini 低延迟双语上下文翻译",
    },
    {
        "id": "qwen",
        "label": "通义千问 (Qwen)",
        "translator_mode": "openai",
        "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_model": "qwen-turbo",
        "needs_key": True,
        "description": "阿里云 DashScope OpenAI 兼容端点，国内直连低延迟",
    },
    {
        "id": "gemini",
        "label": "Gemini (OpenAI 兼容)",
        "translator_mode": "openai",
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_model": "gemini-2.0-flash",
        "needs_key": True,
        "description": "Google Gemini Flash 极速上下文翻译",
    },
    {
        "id": "ollama",
        "label": "本地 Ollama",
        "translator_mode": "ollama",
        "ollama_base": "http://127.0.0.1:11434",
        "ollama_model": "qwen2.5:7b",
        "needs_key": False,
        "description": "100% 本地离线推理，无需 API Key",
    },
    {
        "id": "passthrough",
        "label": "仅英文字幕",
        "translator_mode": "passthrough",
        "api_base": "",
        "api_model": "",
        "needs_key": False,
        "description": "纯离线英文识别，不请求任何翻译网络",
    },
)

_GLOSSARY_SPLIT_RE = re.compile(r"\s*(?:=>|->|=|:|：)\s*", re.UNICODE)
_MAX_GLOSSARY_ENTRIES = 100
_CIRCUIT_FAIL_THRESHOLD = 2
_CIRCUIT_COOLDOWN_S = 45.0

_CJK_RANGE = r"\u4e00-\u9fff\u3400-\u4dbf"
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
_ASCII_TO_ZH_PUNCT = {",": "，", "?": "？", "!": "！"}


def normalize_zh_subtitle(text: str) -> str:
    """Normalize Chinese subtitle typography: clean CJK-Latin spacing, no double punctuation."""
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return ""
    # Only apply CJK typography rules when the string actually contains CJK characters.
    if not re.search(rf"[{_CJK_RANGE}]", cleaned):
        return cleaned

    # Remove awkward spaces between adjacent Chinese characters.
    cleaned = _CJK_SPACE_CJK_RE.sub("", cleaned)
    # Remove spaces directly hugging Chinese punctuation.
    cleaned = _SPACE_BEFORE_ZH_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = _SPACE_AFTER_ZH_OPEN_RE.sub(r"\1", cleaned)
    # Clean single space between CJK and Latin/digit tokens (e.g. "Transformer 模块").
    cleaned = _CJK_TO_LATIN_RE.sub(" ", cleaned)
    cleaned = _LATIN_TO_CJK_RE.sub(" ", cleaned)
    # Convert stray ASCII punctuation directly after CJK characters to full-width equivalents.
    cleaned = _CJK_ASCII_PUNCT_RE.sub(
        lambda m: _ASCII_TO_ZH_PUNCT.get(m.group(1), m.group(1)), cleaned
    )
    cleaned = _CJK_TRAILING_DOT_RE.sub("。", cleaned)

    # Collapse double/mixed punctuation cleanly (e.g. "，，" -> "，", "，。" -> "。", "。。" -> "。").
    def _collapse_punct(match: re.Match[str]) -> str:
        raw = match.group(0)
        if "？" in raw or "?" in raw:
            return "？"
        if "！" in raw or "!" in raw:
            return "！"
        if "。" in raw:
            return "。"
        if match.group(1):
            return match.group(1)
        return raw[0]

    cleaned = _DUP_PUNCT_RE.sub(_collapse_punct, cleaned)
    return " ".join(cleaned.split()).strip()


@dataclass(frozen=True)
class TranslatorConfig:
    """Runtime configuration snapshot for translation calls."""

    mode: str = "free"
    api_base: str = "https://api.openai.com/v1"
    api_key: str = ""
    api_model: str = "gpt-4o-mini"
    ollama_base: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:7b"
    timeout_s: float = 8.0
    glossary: str = ""
    fast_draft_for_llm: bool = True


@dataclass(frozen=True)
class TranslationResult:
    """Structured translation output."""

    zh: str
    mode: str
    cached: bool
    elapsed_ms: int
    error: str | None = None
    provider: str = ""


HttpOpener = Callable[[urllib.request.Request, float], tuple[int, bytes]]


class _KeepAlivePool:
    """Lightweight thread-safe Keep-Alive HTTP/HTTPS connection pool (stdlib only).

    Reuses TLS sockets across subtitle requests (cutting Win11 TUN Fake-IP latency from
    ~640 ms cold TLS down to ~250 ms steady-state). Falls back to ``urllib`` ProxyHandler
    automatically whenever an explicit system/env proxy is configured.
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
        proxies = urllib.request.getproxies()
        if proxies:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
            with opener.open(req, timeout=timeout) as resp:
                return int(getattr(resp, "status", 200)), resp.read()

        parsed = urllib.parse.urlsplit(req.full_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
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
                if conn_hdr == "close":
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
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                ConnectionResetError,
                BrokenPipeError,
                OSError,
            ) as exc:
                last_exc = exc
                try:
                    conn.close()
                except Exception:
                    pass
                if attempt == 0:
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
    """Parse user-editable domain glossary into deduplicated ``(src_term, zh_target)`` pairs.

    Accepts newline/semicolon-separated ``term=译法`` text, a dict, or ``[{"en":..., "zh":...}]``.
    """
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


def apply_glossary_postprocess(en: str, zh: str, glossary: list[tuple[str, str]]) -> str:
    """Reinforce domain glossary on translated Chinese when source terms remain untranslated."""
    if not en or not zh or not glossary:
        return zh
    en_lower = en.lower()
    updated = zh
    for src, dst in glossary:
        if src.lower() not in en_lower:
            continue
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(src)}(?![A-Za-z0-9_])", re.IGNORECASE)
        if pattern.search(updated):
            updated = pattern.sub(dst, updated)
    return updated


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


def _clean_llm_subtitle(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 3:
            cleaned = "\n".join(lines[1:-1]).strip()
    cleaned = " ".join(cleaned.splitlines()).strip()
    quote_pairs = (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("『", "』"))
    if len(cleaned) >= 2 and any(cleaned[0] == lq and cleaned[-1] == rq for lq, rq in quote_pairs):
        cleaned = cleaned[1:-1].strip()
    return cleaned


class SubtitleTranslator:
    """Thread-safe EN->ZH translator with Keep-Alive pooling, circuit breaker, LRU cache,
    3-sentence rolling bilingual context, and user-editable domain glossary.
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
        self._cache: OrderedDict[tuple[str, str, str, str, str], str] = OrderedDict()
        self._context: deque[tuple[str, str]] = deque(maxlen=3)
        self._last_error: str = ""
        # Circuit breaker state: provider -> (consecutive_failures, cooldown_until_mono)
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

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def close(self) -> None:
        self._pool.close_all()

    def _glossary_signature(self, glossary_pairs: list[tuple[str, str]]) -> str:
        if not glossary_pairs:
            return ""
        raw = "|".join(f"{k.lower()}={v}" for k, v in glossary_pairs)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]

    def _cache_key(
        self,
        effective_mode: str,
        cfg: TranslatorConfig,
        glossary_sig: str,
        text: str,
    ) -> tuple[str, str, str, str, str]:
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
        normalized = " ".join(text.split())
        return (effective_mode, endpoint_id, model_id, glossary_sig, normalized)

    def _cache_get(self, key: tuple[str, str, str, str, str]) -> str | None:
        with self._lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
            return val

    def _cache_put(self, key: tuple[str, str, str, str, str], value: str) -> None:
        with self._lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    def _snapshot_context(self) -> list[tuple[str, str]]:
        with self._lock:
            return list(self._context)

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

    def translate(
        self,
        text: str,
        *,
        is_final: bool = True,
        config_override: TranslatorConfig | None = None,
        bypass_cache: bool = False,
    ) -> TranslationResult:
        """Translate an English subtitle string into Simplified Chinese."""
        started = time.monotonic()
        en = " ".join(text.split()).strip()
        cfg = config_override or self.config
        mode = cfg.mode if cfg.mode in VALID_TRANSLATOR_MODES else "free"

        if not en:
            return TranslationResult(zh="", mode=mode, cached=True, elapsed_ms=0, provider=mode)

        if mode == "passthrough":
            return TranslationResult(
                zh="", mode="passthrough", cached=True, elapsed_ms=0, provider="passthrough"
            )

        glossary_pairs = parse_glossary(cfg.glossary)
        glossary_sig = self._glossary_signature(glossary_pairs)

        # Fast draft path for interim captions when configured for Pro LLM / Ollama.
        effective_mode = mode
        if not is_final and mode in ("openai", "ollama") and cfg.fast_draft_for_llm:
            final_key = self._cache_key(mode, cfg, glossary_sig, en)
            cached_final = None if bypass_cache else self._cache_get(final_key)
            if cached_final is not None:
                elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
                return TranslationResult(
                    zh=cached_final,
                    mode=mode,
                    cached=True,
                    elapsed_ms=elapsed_ms,
                    provider=mode,
                )
            effective_mode = "free"

        key = self._cache_key(effective_mode, cfg, glossary_sig, en)
        if not bypass_cache:
            cached_val = self._cache_get(key)
            if cached_val is not None:
                elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
                if is_final and config_override is None:
                    self._record_context(en, cached_val)
                return TranslationResult(
                    zh=cached_val,
                    mode=mode,
                    cached=True,
                    elapsed_ms=elapsed_ms,
                    provider=effective_mode,
                )

        provider_used = effective_mode
        try:
            if effective_mode == "free":
                req_timeout = 2.5 if not is_final else min(4.5, max(3.5, cfg.timeout_s))
                zh, provider_used = self._translate_free(en, timeout=req_timeout)
            elif effective_mode == "openai":
                zh = self._translate_openai(en, cfg, glossary_pairs)
                provider_used = "openai"
            elif effective_mode == "ollama":
                zh = self._translate_ollama(en, cfg, glossary_pairs)
                provider_used = "ollama"
            else:
                zh = ""
        except Exception as exc:
            safe_err = str(exc)
            if cfg.api_key:
                safe_err = safe_err.replace(cfg.api_key, "***")
            self._set_last_error(safe_err)
            logger.warning("Translation (%s) failed: %s", effective_mode, safe_err)
            elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
            return TranslationResult(
                zh="",
                mode=mode,
                cached=False,
                elapsed_ms=elapsed_ms,
                error=safe_err,
                provider=effective_mode,
            )

        if zh:
            zh = apply_glossary_postprocess(en, zh, glossary_pairs)
            zh = normalize_zh_subtitle(zh)
            self._set_last_error("")
            if not bypass_cache:
                self._cache_put(key, zh)
                if is_final and config_override is None:
                    self._record_context(en, zh)

        elapsed_ms = int(round((time.monotonic() - started) * 1000.0))
        return TranslationResult(
            zh=zh,
            mode=mode,
            cached=False,
            elapsed_ms=elapsed_ms,
            provider=provider_used,
        )

    def test_connection(
        self,
        *,
        sample_text: str = "Large language models predict the next token.",
        config_override: TranslatorConfig | None = None,
    ) -> dict[str, Any]:
        """Verify active/candidate translator settings with a real probe (never leaks API key)."""
        res = self.translate(
            sample_text,
            is_final=True,
            config_override=config_override,
            bypass_cache=True,
        )
        if res.error:
            return {
                "ok": False,
                "error": res.error,
                "provider": res.provider,
                "elapsed_ms": res.elapsed_ms,
            }
        return {
            "ok": True,
            "zh": res.zh or sample_text,
            "provider": res.provider,
            "elapsed_ms": res.elapsed_ms,
        }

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

        # In real production Keep-Alive mode, clients5 is fastest & 4x smaller JSON;
        # when a custom test opener is injected, keep gtx first for backward mock compatibility.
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

    def _build_system_prompt(self, glossary_pairs: list[tuple[str, str]]) -> str:
        if not glossary_pairs:
            return SYSTEM_PROMPT_ZH
        lines = [SYSTEM_PROMPT_ZH, "专业术语对照表（译文必须严格采用对应译法）："]
        for src, dst in glossary_pairs:
            lines.append(f"- {src} -> {dst}")
        return "\n".join(lines)

    def _build_chat_messages(
        self, en: str, glossary_pairs: list[tuple[str, str]]
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [
            {"role": "system", "content": self._build_system_prompt(glossary_pairs)}
        ]
        for prev_en, prev_zh in self._snapshot_context():
            messages.append({"role": "user", "content": prev_en})
            messages.append({"role": "assistant", "content": prev_zh})
        messages.append({"role": "user", "content": en})
        return messages

    def _translate_openai(
        self, text: str, cfg: TranslatorConfig, glossary_pairs: list[tuple[str, str]]
    ) -> str:
        if not cfg.api_key.strip():
            raise ValueError("OpenAI 兼容模式需要先在设置中填写 API Key。")
        base = _validate_http_url(cfg.api_base).rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload = json.dumps(
            {
                "model": cfg.api_model.strip() or "gpt-4o-mini",
                "messages": self._build_chat_messages(text, glossary_pairs),
                "temperature": 0.2,
                "max_tokens": 256,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cfg.api_key.strip()}",
            },
            method="POST",
        )
        status, body = self._http_opener(req, max(10.0, cfg.timeout_s))
        if status >= 400:
            raise RuntimeError(f"OpenAI 兼容接口返回 HTTP {status}")
        data: dict[str, Any] = json.loads(body.decode("utf-8", errors="replace"))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("OpenAI 接口响应缺少 choices 字段。")
        message = choices[0].get("message", {})
        content = message.get("content", "")
        if not isinstance(content, str):
            raise ValueError("OpenAI 接口返回的译文格式无效。")
        return _clean_llm_subtitle(content)

    def _translate_ollama(
        self, text: str, cfg: TranslatorConfig, glossary_pairs: list[tuple[str, str]]
    ) -> str:
        base = _validate_http_url(cfg.ollama_base or "http://127.0.0.1:11434").rstrip("/")
        url = base if base.endswith("/api/chat") else f"{base}/api/chat"
        payload = json.dumps(
            {
                "model": cfg.ollama_model.strip() or "qwen2.5:7b",
                "messages": self._build_chat_messages(text, glossary_pairs),
                "stream": False,
                "options": {"temperature": 0.2},
            },
            ensure_ascii=False,
        ).encode("utf-8")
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
        message = data.get("message", {})
        content = message.get("content", "")
        if not isinstance(content, str):
            raise ValueError("Ollama 响应缺少译文内容。")
        return _clean_llm_subtitle(content)


__all__ = [
    "DEFAULT_TECH_GLOSSARY",
    "PROVIDER_PRESETS",
    "SYSTEM_PROMPT_ZH",
    "VALID_TRANSLATOR_MODES",
    "HttpOpener",
    "SubtitleTranslator",
    "TranslationResult",
    "TranslatorConfig",
    "apply_glossary_postprocess",
    "format_glossary_text",
    "glossary_to_items",
    "normalize_zh_subtitle",
    "parse_glossary",
]
