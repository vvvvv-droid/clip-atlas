from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest
from playwright.sync_api import sync_playwright

from clip_atlas.render import audit_html, render_html
from clip_atlas.schema import AtlasDocument, Chapter, Cue, Keyframe, SourceKind

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js"
MINI_WEBP = "data:image/webp;base64,UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("guard_20261225", ROOT / "scripts" / "guard.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load scripts/guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def test_js_lexer_closes_all_statement_context_regex_bypasses_and_preserves_division() -> None:
    regex_bypasses = [
        '"use strict"; if (ok) /foo"/.test(x); el.innerHTML = payload; "tail";',
        '"use strict"; const f = () => /foo"/.test(x); el.innerHTML = payload; "tail";',
        '"use strict"; if (ok) a(); else /foo"/.test(x); el.innerHTML = payload; "tail";',
        '"use strict"; if (ok) { a(); } /foo"/.test(x); el.innerHTML = payload; "tail";',
        '"use strict"; function f() {} /foo"/.test(x); el.innerHTML = payload; "tail";',
        '"use strict"; async function f() {} /foo"/.test(x); el.innerHTML = payload; "tail";',
        '"use strict"; do /foo"/.test(x); while (0); el.innerHTML = payload; "tail";',
        '"use strict"; const z = 1 + /foo"/.test(x); el.innerHTML = payload; "tail";',
    ]
    for payload in regex_bypasses:
        errs = guard.check_js_content("bypass.js", payload)
        assert errs, f"Regex bypass was NOT caught: {payload}"

    division_cases = [
        '"use strict"; ({} / 2, el.innerHTML = payload, 1 / 2);',
        '"use strict"; ((a + b) / 2, el.innerHTML = payload, 1 / 2);',
        '"use strict"; (x++ / 2, el.innerHTML = payload, 1 / 2);',
    ]
    for payload in division_cases:
        errs = guard.check_js_content("div.js", payload)
        assert errs, f"Division case misparsed as regex: {payload}"

    safe_regex = '"use strict"; if (ok) /innerHTML =/.test(x); el.textContent = "ok";'
    assert guard.check_js_content("safe.js", safe_regex) == []


def test_html_audit_webp_srcset_no_fp_and_ping_srcdoc_blocked() -> None:
    from guard_checks.html_audit import check_html_content

    safe_webp = '<img srcset="data:image/webp;base64,//4vLw== 1x">'
    assert check_html_content(safe_webp) == []

    for bad in (
        '<a href="#a" ping="https://evil.example/p">x</a>',
        '<iframe srcdoc="hi"></iframe>',
        '<blockquote cite="javascript:alert(1)">x</blockquote>',
        '<img srcset="data:image/webp;base64,//4vLw== 1x, https://evil.example/a.png 2x">',
    ):
        assert check_html_content(bad), bad


def test_proof_verification_doc_aware_policy_sha_tests_and_env_base_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree_hash = "0123456789abcdef"

    def make_proof(sha: str, mode: str, tests: str, cov: str) -> str:
        sig = guard.compute_proof_signature(tree_hash, 0, mode, tests, cov)
        return (
            f"GUARD_PROOF: sha={sha} | code_tree={tree_hash} | dirty=0 | "
            f"mode={mode} | utc=2026-12-25T06:00:00Z | tests={tests} | "
            f"branch_cov={cov} | sig={sig}\n"
        )

    # 1. Invalid sha (uncommitted or too short) & mismatched expected_tests rejected
    doc = tmp_path / "HANDOFF.md"
    doc.write_text(make_proof("uncommitted", "dev", "142", "100%"), encoding="utf-8")
    sha_errs = guard.verify_proof_in_file(doc, expected_code_tree=tree_hash)
    assert any("invalid commit sha" in e for e in sha_errs)

    doc.write_text(make_proof("abcdef1", "dev", "1", "100%"), encoding="utf-8")
    cnt_errs = guard.verify_proof_in_file(doc, expected_code_tree=tree_hash, expected_tests=142)
    assert any("does not match actual pytest run" in e for e in cnt_errs)
    assert guard.verify_proof_in_file(doc, expected_code_tree=tree_hash, expected_tests=1) == []

    # 2. Doc-aware policy in _doc_proof_policy & _handle_verify_only
    assert guard._doc_proof_policy(Path("docs/HANDOFF.md"), "dev") == ({"dev"}, 100)
    assert guard._doc_proof_policy(Path("docs/NIGHTLY_REPORT.md"), "dev") == (
        {"nightly", "ci-nightly"},
        100,
    )
    assert guard._doc_proof_policy(Path("docs/CUSTOM.md"), "ci-dev") == ({"dev"}, 100)

    forged_handoff = tmp_path / "HANDOFF.md"
    forged_handoff.write_text(make_proof("deadbeef", "nightly", "1", "93%"), encoding="utf-8")
    with (
        patch("guard_checks.proof.compute_code_tree_hash", return_value=tree_hash),
        patch("guard_checks.proof._check_code_tree_cleanliness", return_value=[]),
    ):
        assert guard._handle_verify_only(forged_handoff, as_json=True) == 1
        forged_handoff.write_text(make_proof("deadbeef", "dev", "142", "100%"), "utf-8")
        assert guard._handle_verify_only(forged_handoff, as_json=True) == 0

        nightly_doc = tmp_path / "NIGHTLY_REPORT.md"
        nightly_doc.write_text(make_proof("deadbeef", "dev", "142", "100%"), "utf-8")
        assert guard._handle_verify_only(nightly_doc, as_json=True) == 1
        nightly_doc.write_text(make_proof("deadbeef", "nightly", "142", "100%"), "utf-8")
        assert guard._handle_verify_only(nightly_doc, as_json=True) == 0

    # 3. Event-aware GUARD_BASE_REF ignores all-zero SHA and validates commit existence
    monkeypatch.setenv("GUARD_BASE_REF", "0" * 40)
    assert guard.resolve_env_base_ref(quiet=True) is None
    monkeypatch.setenv("GUARD_BASE_REF", "HEAD")
    assert guard.resolve_env_base_ref(quiet=True) == "HEAD"
    monkeypatch.setenv("GUARD_BASE_REF", "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")
    assert guard.resolve_env_base_ref(quiet=True) is None

    # 4. Circuit breaker writes pure LF
    cb_file = tmp_path / "attempts.json"
    monkeypatch.setenv("CLIP_ATLAS_ATTEMPTS_FILE", str(cb_file))
    guard.update_circuit_breaker("nightly/lf-test", passed=False)
    assert b"\r\n" not in cb_file.read_bytes()


def test_frontend_clipboard_feedback_export_stripping_and_iframe_allow(tmp_path: Path) -> None:
    doc = AtlasDocument(
        doc_id="aa22bb33cc44dd55",
        title="Frontend Audit E2E",
        source_kind=SourceKind.WEB_VIDEO,
        source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        duration_ms=10_000,
        chapters=[Chapter(id=0, title="Intro Topic", start_ms=0, end_ms=10_000, cue_ids=[0])],
        cues=[Cue(id=0, start_ms=1000, end_ms=5000, text_primary="Test cue", chapter_id=0)],
        keyframes=[
            Keyframe(id=0, timestamp_ms=1000, chapter_id=0, webp_base64=MINI_WEBP, phash="0" * 16)
        ],
    )
    out_html = tmp_path / "fe_audit.html"
    exported_path = tmp_path / "fe_exported.html"
    render_html(doc, output_path=out_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(accept_downloads=True)
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.add_init_script(
            "Object.defineProperty(navigator, 'clipboard', {"
            "  value: { writeText: () => Promise.reject(new Error('denied')) },"
            "  configurable: true,"
            "});"
        )
        page.goto(out_html.resolve().as_uri(), wait_until="domcontentloaded")

        # 1. Clipboard failure displays clear user feedback instead of silent swallow
        page.locator("#copy-md-btn").click()
        page.wait_for_timeout(100)
        assert "复制失败" in page.locator("#player-status").inner_text()

        # 2. Export strips injected embed/object/base/extra style/non-atlas JSON script
        page.evaluate(
            "() => {"
            "  const emb = document.createElement('embed');"
            "  emb.src = 'https://evil.example/e.swf'; document.body.appendChild(emb);"
            "  const st = document.createElement('style');"
            "  st.textContent = 'body{background:url(https://evil.example/bg.png)}';"
            "  document.head.appendChild(st);"
            "  const js = document.createElement('script');"
            "  js.type = 'application/json'; js.id = 'ext-junk'; js.textContent = '{}';"
            "  document.body.appendChild(js);"
            "}"
        )
        with page.expect_download() as dl_info:
            page.locator("#export-html-btn").click()
        dl_info.value.save_as(str(exported_path))
        exported = exported_path.read_text(encoding="utf-8")
        assert "evil.example" not in exported
        assert "ext-junk" not in exported
        assert audit_html(exported).doc_id == doc.doc_id
        assert errors == []
        browser.close()

    # 3. player.js mountEmbedFrame sets allow="autoplay; fullscreen"
    player_src = (JS_DIR / "player.js").read_text(encoding="utf-8")
    assert 'frame.allow = "autoplay; fullscreen"' in player_src
    proc = subprocess.run(
        ["node", "-e", f"require({json.dumps(str(JS_DIR / 'player.js'))}); console.log('OK');"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=True,
    )
    assert proc.stdout.strip() == "OK"
