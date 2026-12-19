from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_frontend", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def check_html_content(html_text: str) -> list[str]:
    from guard_checks.frontend import check_html_content as _check

    result: list[str] = _check(html_text)
    return result


def decode_js_escapes(text: str) -> str:
    from guard_checks.js_lexer import decode_js_escapes as _decode

    result: str = _decode(text)
    return result


def test_js_lexer_division_after_brace_of_and_keyword_property_not_stripped() -> None:
    # J-1: "/" after } / identifier "of" / property "obj.return" is division;
    # the forbidden assignment between the two slashes must stay visible.
    attacks = [
        r'"use strict"; ({} / 2, el.innerHTML = payload, 1 / 2);',
        r'"use strict"; of / 2, el.innerHTML = payload, 1 / 2;',
        r'"use strict"; obj.return / 2, el.innerHTML = payload, 1 / 2;',
        r'"use strict"; obj . return / 2, el.innerHTML = payload, 1 / 2;',
    ]
    for payload in attacks:
        stripped = guard.strip_js_comments_and_strings(payload)
        assert "el.innerHTML = payload" in stripped, payload
        assert guard.check_js_content("attack.js", payload), payload
    # Genuine regex literals are still stripped (no false positive).
    safe = r'"use strict"; function f() { return /innerHTML =/.test(x); }'
    assert "innerHTML" not in guard.strip_js_comments_and_strings(safe)
    assert guard.check_js_content("safe.js", safe) == []


def test_js_innerhtml_assignment_bypasses_blocked() -> None:
    attacks = [
        r'"use strict"; el.innerHTML += payload;',
        r'"use strict"; el.outerHTML += payload;',
        r'"use strict"; el. innerHTML = payload;',
        r'"use strict"; el . srcdoc = payload;',
        r'"use strict"; el.inner\u0048TML = payload;',
        r'"use strict"; el.inner\u{48}TML = payload;',
        r'"use strict"; el["inner\u0048TML"] = payload;',
        r'"use strict"; el["inner\x48TML"] = payload;',
        r'"use strict"; Object.assign(el, {innerHTML: payload});',
        r'"use strict"; Object.assign(getEl(), {srcdoc: payload});',
        r'"use strict"; Object.assign(el, {"innerHTML": payload});',
        r'"use strict"; Object.defineProperty(el, "innerHTML", {value: payload});',
        r'"use strict"; Reflect.set(el, "outerHTML", payload);',
    ]
    for payload in attacks:
        assert guard.check_js_content("attack.js", payload), payload
    safe = [
        r'"use strict"; const o = Object.assign({a: 1}, payload); el.textContent = o.a;',
        r'"use strict"; if (el.innerHTML === "") { el.textContent = "x"; }',
        r'"use strict"; const s = "innerHTML = fetch("; el.textContent = s;',
        r'"use strict"; const s = "\\u0066etch("; el.textContent = s;',
    ]
    for payload in safe:
        assert guard.check_js_content("safe.js", payload) == [], payload


def test_js_indirect_eval_and_network_bypasses_blocked() -> None:
    attacks = [
        r'"use strict"; (0,eval)(payload);',
        r'"use strict"; (0, eval)(payload);',
        r'"use strict"; (eval)(payload);',
        r'"use strict"; const e = (0,Function); e("return 1")();',
        r'"use strict"; fetch("/x");',
        r'"use strict"; fet\u0063h("/x");',
        r'"use strict"; window["fetch"]("/x");',
        r'"use strict"; const x = new XMLHttpRequest();',
        r'"use strict"; const w = new WebSocket("wss://example.invalid");',
        r'"use strict"; navigator.sendBeacon("/x", data);',
        r'"use strict"; import("mod.js");',
        r'"use strict"; const p = import (url);',
    ]
    for payload in attacks:
        assert guard.check_js_content("attack.js", payload), payload


def test_decode_js_escapes_normalizes_and_keeps_literal_text() -> None:
    assert decode_js_escapes(r"inner\u0048TML") == "innerHTML"
    assert decode_js_escapes(r"inner\u{48}TML") == "innerHTML"
    assert decode_js_escapes(r"inner\x48TML") == "innerHTML"
    assert decode_js_escapes(r"\\u0048") == r"\\u0048"
    assert decode_js_escapes(r"\u{110000}") == r"\u{110000}"


def test_html_parser_bypasses_blocked() -> None:
    attacks = [
        # Duplicate attributes: parser sees every copy, entities decoded.
        '<a href="ok" href="&#106;avascript:alert(1)">x</a>',
        '<img src="ok.png" src="https://evil.example/x.png">',
        '<a href="&#106;avascript:alert(1)">x</a>',
        '<a href="java&#9;script:alert(1)">x</a>',
        '<iframe srcdoc="&lt;script&gt;alert(1)&lt;/script&gt;"></iframe>',
        '<img srcset="ok.png 1x, https://evil.example/x.png 2x">',
        '<img srcset="//evil.example/x.png 1x">',
        '<meta http-equiv="refresh" content="0;url=https://evil.example/">',
        '<meta http-equiv="ref&#114;esh" content="0;url=javascript:alert(1)">',
        '<div onclick="alert(1)"></div>',
        "<div onclick></div>",
        '<form action="https://evil.example/collect"></form>',
        '<video poster="https://evil.example/p.png"></video>',
        '<a href="data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==">x</a>',
        '<base href="https://evil.example/">',
        '<button formaction="javascript:alert(1)">x</button>',
        '<img src="https://evil.example/x.png"/>',
        "<script>alert(1)</script>",
    ]
    for payload in attacks:
        assert check_html_content(payload), payload
    # Parser-specific path (regex fallback cannot see through the entity).
    errs = check_html_content('<a href="ok" href="&#106;avascript:alert(1)">x</a>')
    assert any("unsafe href URL" in e for e in errs), errs
    errs = check_html_content('<img srcset="ok.png 1x, https://evil.example/x.png 2x">')
    assert any("unsafe srcset URL" in e for e in errs), errs


def test_html_safe_markup_allowed() -> None:
    safe = [
        '<div id="x" class="y"><button type="button">ok</button></div>',
        '<a href="#section">anchor</a><img src="data:image/png;base64,iVBORw0KGgo=">',
        '<input type="file" hidden>',
        '<script id="d" type="application/json">{{ atlas_json | safe }}</script>',
        "<script>{{ js_views | safe }}</script>",
    ]
    for payload in safe:
        assert check_html_content(payload) == [], payload


def test_js_alias_and_concat_bypasses_blocked() -> None:
    attacks = [
        '"use strict"; el["inner" + "HTML"] = payload;',
        '"use strict"; const a = Object.assign; a(el, {innerHTML: payload});',
        '"use strict"; const e = window.eval; e(payload);',
        '"use strict"; el["insertAdjacentHTML"]("beforeend", payload);',
        '"use strict"; document["write"](payload);',
    ]
    for payload in attacks:
        assert guard.check_js_content("x.js", payload), payload


def test_html_script_tag_variants_blocked() -> None:
    attacks = [
        "<script>alert(1)</script >",
        '<script type="text/javascript" type="application/json">alert(1)</script>',
        "<style>@import 'https://evil.example/x.css';</style>",
    ]
    for payload in attacks:
        assert check_html_content(payload), payload
