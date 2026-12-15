from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ATTEMPTS_FILE = ROOT / ".nightly_attempts.json"

RED_ZONE_FILES = {
    "AGENTS.md",
    "pyproject.toml",
    ".gitattributes",
    ".editorconfig",
    ".gitignore",
    "scripts/guard.py",
    "docs/SPEC.md",
    "docs/TASKS.md",
    "docs/HANDOFF.md",
    "docs/GUARD_AND_SETUP.md",
    "src/clip_atlas/schema.py",
    "src/clip_atlas/errors.py",
    "src/clip_atlas/render/templates/style.css",
}
RED_ZONE_PREFIXES = (".github/workflows/", "vps/", "skills/")
LAYERS = {"sources", "ingest", "analyze", "render"}
CODE_TREE_TARGETS = ("src", "tests", "pyproject.toml", "scripts/guard.py")

MAX_PY_LINES = 350
MAX_CLI_LINES = 120
MAX_HTML_LINES = 150
MAX_JS_LINES = 250
MAX_NIGHTLY_YELLOW_CHANGED_LINES = 150
MAX_NIGHTLY_ATTEMPTS = 3
EXIT_CIRCUIT_BREAKER = 5
MIN_LAYER_PARTS = 2
MIN_NUMSTAT_PARTS = 2

DIFF_ANTI_CHEAT: list[tuple[str, str]] = [
    (r"^\+.*#\s*type:\s*ignore\b", "# type: ignore added"),
    (r"^\+.*#\s*(ruff:\s*)?noqa\b", "# noqa added"),
    (r"^\+.*#\s*fmt:\s*off\b", "# fmt: off added"),
    (r"^\+.*#\s*pragma:\s*no\s*cover\b", "# pragma: no cover added"),
    (r"^\+.*(pytest\.mark\.(skip|xfail)|@unittest\.skip)", "Skipped/xfail test added"),
    (r"^\+\s*assert\s+(True|1)\s*$", "Dummy assert True/1 added"),
    (r"^-\s*def\s+test_", "Existing test function deleted or renamed"),
]

UNTRACKED_ANTI_CHEAT: list[tuple[str, str]] = [
    (r"#\s*type:\s*ignore\b", "# type: ignore in untracked file"),
    (r"#\s*(ruff:\s*)?noqa\b", "# noqa in untracked file"),
    (r"#\s*fmt:\s*off\b", "# fmt: off in untracked file"),
    (r"#\s*pragma:\s*no\s*cover\b", "# pragma: no cover in untracked file"),
    (r"(pytest\.mark\.(skip|xfail)|@unittest\.skip)", "Skipped/xfail in untracked file"),
    (r"^\s*assert\s+(True|1)\s*$", "Dummy assert True/1 in untracked file"),
]

FORBIDDEN_JS_PATTERNS: list[tuple[str, str]] = [
    (r"\bcrypto\.subtle\b", "crypto.subtle is unavailable under file://"),
    (r"\.(innerHTML|outerHTML)\s*=", "Direct innerHTML/outerHTML assignment (XSS risk)"),
    (r"\.insertAdjacentHTML\s*\(", "insertAdjacentHTML is forbidden (XSS risk)"),
    (r"\.createContextualFragment\s*\(", "createContextualFragment is forbidden (XSS risk)"),
    (r"\b(eval|document\.write)\s*\(", "Forbidden eval/document.write"),
    (r"\bnew\s+Function\s*\(", "Forbidden dynamic Function constructor"),
    (r"\bset(?:Timeout|Interval)\s*\(\s*\"\"", "String-based setTimeout/setInterval is forbidden"),
    (r"\bvar\s+", "Use const/let instead of var"),
    (r"(?<![=!])==(?!=)|(?<![=!])!=(?!=)", "Use strict === / !== instead of == / !="),
    (r"\bconsole\.log\s*\(", "Remove console.log debugging statements"),
]

FORBIDDEN_RAW_JS_PATTERNS: list[tuple[str, str]] = [
    (r"""\.setAttribute\s*\(\s*['"`]on[a-z]+['"`]""", "Inline event handler setAttribute('on...')"),
    (r"""['"`]\s*javascript\s*:""", "javascript: URI literal is forbidden (XSS risk)"),
]

PROOF_REGEX = re.compile(
    r"GUARD_PROOF:\s*sha=(?P<sha>[0-9a-f]+|uncommitted)\s*\|\s*"
    r"code_tree=(?P<code_tree>[0-9a-f]{16})\s*\|\s*"
    r"dirty=(?P<dirty>[01])\s*\|\s*"
    r"mode=(?P<mode>[a-z-]+)\s*\|\s*"
    r"utc=(?P<utc>\S+)\s*\|\s*"
    r"tests=(?P<tests>\S+)\s*\|\s*"
    r"branch_cov=(?P<cov>\S+)\s*\|\s*"
    r"sig=(?P<sig>[0-9a-f]{16})"
)


def run(
    cmd: list[str], timeout: int = 300, *, quiet: bool = False
) -> subprocess.CompletedProcess[str]:
    if not quiet:
        print(f"$ {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def is_red_zone(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return norm in RED_ZONE_FILES or norm.startswith(RED_ZONE_PREFIXES)


def strip_js_comments_and_strings(text: str) -> str:
    """Strip comments, quoted strings, template literals, and regex literals safely."""
    pattern = (
        r"//[^\n]*"
        r"|/\*[\s\S]*?\*/"
        r"|'(?:\\.|[^'\\])*'"
        r"|\"(?:\\.|[^\"\\])*\""
        r"|`(?:\\.|[^`\\])*`"
        r"|(?<=[=(:,!&|?;\n])\s*/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\n])+/[gimsuy]*"
    )
    return re.sub(pattern, '""', text)


def _layer_from_module(name: str) -> str | None:
    parts = name.split(".")
    if len(parts) >= MIN_LAYER_PARTS and parts[0] == "clip_atlas" and parts[1] in LAYERS:
        return parts[1]
    return None


def _extract_dynamic_import_layers(node: ast.Call) -> list[str]:
    func = node.func
    is_import_call = (isinstance(func, ast.Name) and func.id == "__import__") or (
        isinstance(func, ast.Attribute) and func.attr == "import_module"
    )
    if not is_import_call or not node.args:
        return []
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        layer = _layer_from_module(first.value)
        return [layer] if layer else []
    return ["<dynamic>"]


def extract_imported_layers(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Call):
        return _extract_dynamic_import_layers(node)
    if isinstance(node, ast.Import):
        return [layer for a in node.names if (layer := _layer_from_module(a.name))]
    if not isinstance(node, ast.ImportFrom):
        return []
    mod = node.module or ""
    if node.level == 0:
        layer = _layer_from_module(mod)
        return [layer] if layer else []
    if not mod:
        return [a.name for a in node.names if a.name in LAYERS]
    first = mod.split(".")[0]
    return [first] if first in LAYERS else []


def _is_broad_exception_type(exc_type: ast.expr | None) -> bool:
    if exc_type is None:
        return True
    broad = {"Exception", "BaseException"}
    if isinstance(exc_type, ast.Name):
        return exc_type.id in broad
    if isinstance(exc_type, ast.Tuple):
        return any(isinstance(elt, ast.Name) and elt.id in broad for elt in exc_type.elts)
    return False


def _is_inert_stmt(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass | ast.Continue):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        return True
    if isinstance(stmt, ast.Assign):
        return all(isinstance(t, ast.Name) and t.id == "_" for t in stmt.targets)
    if isinstance(stmt, ast.Return):
        return stmt.value is None or (
            isinstance(stmt.value, ast.Constant) and stmt.value.value is None
        )
    return False


def is_silent_except_handler(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    if not _is_broad_exception_type(handler.type):
        return False
    return bool(handler.body) and all(_is_inert_stmt(stmt) for stmt in handler.body)


def _is_dummy_assert(node: ast.Assert) -> bool:
    test = node.test
    if isinstance(test, ast.Constant) and bool(test.value) is True:
        return True
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return isinstance(test.operand, ast.Constant) and bool(test.operand.value) is False
    return False


def check_py_source_file(py_file: Path, src_root: Path) -> list[str]:
    errors: list[str] = []
    rel = py_file.relative_to(src_root)
    rel_posix = rel.as_posix()
    lines = py_file.read_text(encoding="utf-8").splitlines()
    limit = MAX_CLI_LINES if rel_posix == "cli.py" else MAX_PY_LINES
    if len(lines) > limit:
        errors.append(f"Python line limit exceeded ({len(lines)} > {limit}): {rel_posix}")
    tree = ast.parse("\n".join(lines), filename=str(py_file))
    current_layer = rel.parts[0] if len(rel.parts) > 1 else ""
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and is_silent_except_handler(node):
            errors.append(f"Silent or bare except forbidden in {rel_posix}:{node.lineno}")
        if current_layer in LAYERS:
            for target in extract_imported_layers(node):
                if target != current_layer:
                    errors.append(
                        f"Cross-layer import forbidden in {rel_posix}:{getattr(node, 'lineno', 0)}:"
                        f" '{current_layer}' cannot import '{target}' (use schema.py)"
                    )
    return errors


def check_test_ast_file(py_file: Path, tests_root: Path) -> list[str]:
    errors: list[str] = []
    rel_posix = py_file.relative_to(tests_root).as_posix()
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and is_silent_except_handler(node):
            errors.append(f"Silent/bare except forbidden in tests/{rel_posix}:{node.lineno}")
        if isinstance(node, ast.Assert) and _is_dummy_assert(node):
            errors.append(f"Dummy constant assert forbidden in tests/{rel_posix}:{node.lineno}")
    return errors


def check_python_architecture() -> list[str]:
    errors: list[str] = []
    src_root = ROOT / "src" / "clip_atlas"
    if src_root.exists():
        for py_file in sorted(src_root.rglob("*.py")):
            errors.extend(check_py_source_file(py_file, src_root))
    tests_root = ROOT / "tests"
    if tests_root.exists():
        for py_file in sorted(tests_root.rglob("*.py")):
            errors.extend(check_test_ast_file(py_file, tests_root))
    return errors


def check_js_content(name: str, content: str) -> list[str]:
    errors: list[str] = []
    lines = content.splitlines()
    if len(lines) > MAX_JS_LINES:
        errors.append(f"JS line limit exceeded ({len(lines)} > {MAX_JS_LINES}): {name}")
    if not content.lstrip().startswith('"use strict";'):
        errors.append(f"JS must start with '\"use strict\";': {name}")
    for pattern, msg in FORBIDDEN_RAW_JS_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            errors.append(f"JS security violation in {name}: {msg}")
    sanitized = strip_js_comments_and_strings(content)
    for pattern, msg in FORBIDDEN_JS_PATTERNS:
        if re.search(pattern, sanitized):
            errors.append(f"JS policy violation in {name}: {msg}")
    return errors


def _check_js_file(js_file: Path, *, quiet: bool = False) -> list[str]:
    content = js_file.read_text(encoding="utf-8")
    errors = check_js_content(js_file.name, content)
    res = run(["node", "--check", str(js_file)], timeout=30, quiet=quiet)
    if res.returncode != 0:
        errors.append(f"JS syntax error in {js_file.name}:\n{res.stderr}")
    return errors


def check_frontend_templates(*, quiet: bool = False) -> list[str]:
    errors: list[str] = []
    tpl_dir = ROOT / "src" / "clip_atlas" / "render" / "templates"
    base_html = tpl_dir / "base.html"
    if base_html.exists():
        html_text = base_html.read_text(encoding="utf-8")
        if len(html_text.splitlines()) > MAX_HTML_LINES:
            errors.append(f"base.html line limit exceeded (> {MAX_HTML_LINES})")
        script_re = r"<script(?![^>]*type=[\"']application/json[\"'])[^>]*>(.*?)</script>"
        for match in re.finditer(script_re, html_text, re.DOTALL):
            body = re.sub(
                r"\{%.*?%\}|\{\{\s*[A-Za-z0-9_.\s|]+\}\}",
                "",
                match.group(1),
                flags=re.DOTALL,
            ).strip()
            if body:
                errors.append("base.html contains inline JS logic; move all logic to js/*.js")
    js_dir = tpl_dir / "js"
    if not js_dir.exists():
        return errors
    if not shutil.which("node"):
        return ["Node.js is required for JS syntax verification but was not found on PATH"]
    for js_file in sorted(js_dir.glob("*.js")):
        errors.extend(_check_js_file(js_file, quiet=quiet))
    return errors


def _check_assert_weakening(test_diff: str) -> list[str]:
    removed = len(re.findall(r"^-\s*assert\b", test_diff, re.MULTILINE))
    added = len(re.findall(r"^\+\s*assert\b", test_diff, re.MULTILINE))
    if removed > added:
        return [
            f"Assertion weakening detected in tests/: removed {removed} asserts vs added {added}"
        ]
    return []


def check_anti_cheat(base_ref: str, *, quiet: bool = False) -> list[str]:
    errors: list[str] = []
    diff_res = run(["git", "diff", base_ref, "--", "src/", "tests/"], quiet=quiet)
    if diff_res.returncode == 0:
        for pattern, msg in DIFF_ANTI_CHEAT:
            if re.search(pattern, diff_res.stdout, re.MULTILINE):
                errors.append(f"Anti-cheat rule triggered: {msg}")
    test_diff = run(["git", "diff", base_ref, "--", "tests/"], quiet=quiet)
    if test_diff.returncode == 0:
        errors.extend(_check_assert_weakening(test_diff.stdout))
    untracked = run(
        ["git", "ls-files", "--others", "--exclude-standard", "src/", "tests/"],
        quiet=quiet,
    ).stdout.splitlines()
    for rel_str in untracked:
        p = ROOT / rel_str
        if p.is_file() and p.suffix == ".py":
            text = p.read_text(encoding="utf-8", errors="replace")
            for pattern, msg in UNTRACKED_ANTI_CHEAT:
                if re.search(pattern, text, re.MULTILINE):
                    errors.append(f"Anti-cheat rule triggered ({rel_str}): {msg}")
    return errors


def _count_yellow_zone_lines(*, quiet: bool = False) -> int:
    stat_res = run(["git", "diff", "--numstat", "origin/dev", "--", "src/"], quiet=quiet)
    total = 0
    for line in stat_res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= MIN_NUMSTAT_PARTS and parts[0].isdigit() and parts[1].isdigit():
            total += int(parts[0]) + int(parts[1])
    untracked = run(
        ["git", "ls-files", "--others", "--exclude-standard", "src/"], quiet=quiet
    ).stdout
    for rel_str in untracked.splitlines():
        p = ROOT / rel_str
        if p.is_file():
            total += len(p.read_text(encoding="utf-8", errors="replace").splitlines())
    return total


def resolve_current_branch(*, quiet: bool = False) -> str:
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], quiet=quiet).stdout.strip()
    if branch == "HEAD":
        return os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME") or branch
    return branch


def check_nightly_boundaries(*, quiet: bool = False) -> tuple[str, list[str]]:
    errors: list[str] = []
    branch = resolve_current_branch(quiet=quiet)
    if not branch.startswith("nightly/"):
        errors.append(f"Nightly mode requires 'nightly/*' branch, got '{branch}'")
    ancestor_res = run(["git", "merge-base", "--is-ancestor", "origin/dev", "HEAD"], quiet=quiet)
    if ancestor_res.returncode != 0:
        errors.append("Branch is not based on latest origin/dev; run git fetch && recreate branch")
    changed = run(["git", "diff", "--name-only", "origin/dev"], quiet=quiet).stdout.splitlines()
    untracked = run(["git", "ls-files", "--others", "--exclude-standard"], quiet=quiet).stdout
    for rel_path in [*changed, *untracked.splitlines()]:
        if is_red_zone(rel_path):
            errors.append(
                f"RED ZONE violation: {rel_path} cannot be modified/added in nightly mode"
            )
    fixtures_cmd = [
        "git",
        "diff",
        "--diff-filter=MD",
        "--name-only",
        "origin/dev",
        "--",
        "tests/fixtures/",
    ]
    if run(fixtures_cmd, quiet=quiet).stdout.strip():
        errors.append("Golden fixtures violation: modifying/deleting tests/fixtures/* is forbidden")
    del_cmd = ["git", "diff", "--diff-filter=D", "--name-only", "origin/dev", "--", "tests/"]
    if run(del_cmd, quiet=quiet).stdout.strip():
        errors.append("Test deletion violation: deleting existing files under tests/ is forbidden")
    total_changed = _count_yellow_zone_lines(quiet=quiet)
    if total_changed > MAX_NIGHTLY_YELLOW_CHANGED_LINES:
        errors.append(
            f"Yellow zone diff limit exceeded ({total_changed} > "
            f"{MAX_NIGHTLY_YELLOW_CHANGED_LINES} lines)"
        )
    return branch, errors


def _read_attempts() -> dict[str, int]:
    if not ATTEMPTS_FILE.exists():
        return {}
    try:
        raw = json.loads(ATTEMPTS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): int(v) for k, v in raw.items() if isinstance(v, int)}


def update_circuit_breaker(branch: str, *, passed: bool) -> int:
    data = _read_attempts()
    data[branch] = 0 if passed else data.get(branch, 0) + 1
    ATTEMPTS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data[branch]


def compute_code_tree_hash(*, quiet: bool = True) -> str:
    """Hash git tree/blob IDs of code/test/guard targets (immune to docs/ commits)."""
    parts: list[str] = []
    for target in CODE_TREE_TARGETS:
        res = run(["git", "rev-parse", f"HEAD:{target}"], quiet=quiet)
        obj = res.stdout.strip() if res.returncode == 0 else "missing"
        parts.append(f"{target}={obj}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def compute_proof_signature(code_tree: str, dirty: int, mode: str, tests: str, cov: str) -> str:
    payload = f"clip-atlas-v3|{code_tree}|{dirty}|{mode}|{tests}|{cov}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def verify_proof_in_file(doc_path: Path, *, expected_code_tree: str | None = None) -> list[str]:
    if not doc_path.exists():
        return [f"Proof document not found: {doc_path}"]
    text = doc_path.read_text(encoding="utf-8")
    matches = list(PROOF_REGEX.finditer(text))
    if not matches:
        return [f"No canonical v3 GUARD_PROOF found in {doc_path}"]
    m = matches[-1]
    dirty = int(m.group("dirty"))
    code_tree = m.group("code_tree")
    mode = m.group("mode")
    tests = m.group("tests")
    cov = m.group("cov")
    sig = m.group("sig")
    errors: list[str] = []
    if dirty != 0:
        errors.append(f"GUARD_PROOF has dirty={dirty} (must be 0)")
    expected_sig = compute_proof_signature(code_tree, dirty, mode, tests, cov)
    if sig != expected_sig:
        errors.append(f"GUARD_PROOF signature mismatch (got {sig}, expected {expected_sig})")
    actual_tree = expected_code_tree if expected_code_tree is not None else compute_code_tree_hash()
    if code_tree != actual_tree:
        errors.append(
            f"GUARD_PROOF code_tree mismatch (recorded={code_tree}, actual={actual_tree})"
        )
    return errors


def _run_quality_commands(*, quiet: bool = False) -> tuple[str, list[str]]:
    errors: list[str] = []
    pytest_out = ""
    cmds = [
        [sys.executable, "-m", "ruff", "check", "."],
        [sys.executable, "-m", "ruff", "format", "--check", "."],
        [sys.executable, "-m", "mypy", "src"],
        [sys.executable, "-m", "pytest", "--cov=clip_atlas", "--cov-branch", "--cov-fail-under=80"],
    ]
    for cmd in cmds:
        res = run(cmd, quiet=quiet)
        if "pytest" in cmd:
            pytest_out = res.stdout
        if res.returncode != 0:
            tail = (res.stdout + "\n" + res.stderr).strip()[-1200:]
            errors.append(f"Command failed: {' '.join(cmd)}\n{tail}")
    return pytest_out, errors


def _resolve_dev_base_ref(*, quiet: bool = False) -> str | None:
    if run(["git", "rev-parse", "--verify", "origin/dev"], quiet=quiet).returncode == 0:
        return "origin/dev"
    if run(["git", "rev-parse", "--verify", "HEAD"], quiet=quiet).returncode == 0:
        return "HEAD"
    return None


def _collect_mode_errors(mode: str, *, quiet: bool = False) -> tuple[str, list[str]]:
    if mode in {"nightly", "ci-nightly"}:
        branch, errors = check_nightly_boundaries(quiet=quiet)
        errors.extend(check_anti_cheat("origin/dev", quiet=quiet))
        return branch, errors
    base_ref = _resolve_dev_base_ref(quiet=quiet)
    if not base_ref:
        return "", []
    errors = check_anti_cheat(base_ref, quiet=quiet)
    red_touched = [
        p
        for p in run(["git", "diff", "--name-only", base_ref], quiet=quiet).stdout.splitlines()
        if is_red_zone(p)
    ]
    if red_touched and not quiet:
        print(f"[NOTICE] Red-zone files modified in dev (record ADR): {red_touched}")
    return "", errors


def build_guard_proof(mode: str, pytest_out: str) -> str:
    sha = run(["git", "rev-parse", "--short", "HEAD"], quiet=True).stdout.strip() or "uncommitted"
    dirty = 1 if run(["git", "status", "--porcelain"], quiet=True).stdout.strip() else 0
    code_tree = compute_code_tree_hash(quiet=True)
    passed_match = re.search(r"(\d+)\s+passed", pytest_out)
    cov_match = re.search(r"TOTAL\s+.*?(\d+%)", pytest_out)
    passed_count = passed_match.group(1) if passed_match else "?"
    cov_pct = cov_match.group(1) if cov_match else "?"
    utc_now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig = compute_proof_signature(code_tree, dirty, mode, passed_count, cov_pct)
    return (
        f"GUARD_PROOF: sha={sha} | code_tree={code_tree} | dirty={dirty} | "
        f"mode={mode} | utc={utc_now} | tests={passed_count} | "
        f"branch_cov={cov_pct} | sig={sig}"
    )


def _preflight_circuit_breaker(mode: str) -> int | None:
    if mode != "nightly":
        return None
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], quiet=True).stdout.strip()
    attempts = _read_attempts().get(branch, 0)
    if attempts >= MAX_NIGHTLY_ATTEMPTS:
        print(
            f"[CIRCUIT_BREAKER_OPEN] Branch '{branch}' already reached "
            f"{attempts}/{MAX_NIGHTLY_ATTEMPTS} failures. Rollback src/ and escalate."
        )
        return EXIT_CIRCUIT_BREAKER
    return None


def _handle_verify_only(doc_path: Path, *, as_json: bool) -> int:
    proof_errors = verify_proof_in_file(doc_path)
    if as_json:
        print(json.dumps({"ok": not proof_errors, "errors": proof_errors}, indent=2))
    elif proof_errors:
        for err in proof_errors:
            print(f"[FAIL] {err}")
    else:
        print(f"[PASS] Canonical GUARD_PROOF verified in {doc_path}")
    return 1 if proof_errors else 0


def _emit_failure(mode: str, branch: str, errors: list[str], *, as_json: bool) -> int:
    is_nightly = mode == "nightly" and bool(branch)
    attempts = update_circuit_breaker(branch, passed=False) if is_nightly else 0
    if as_json:
        payload = {"ok": False, "mode": mode, "attempts": attempts, "errors": errors}
        print(json.dumps(payload, indent=2))
    else:
        print("\n=== GUARD FAILED ===")
        for err in errors:
            print(f"[FAIL] {err}")
        if is_nightly:
            print(f"[NIGHTLY_ATTEMPT] {attempts}/{MAX_NIGHTLY_ATTEMPTS}")
            if attempts >= MAX_NIGHTLY_ATTEMPTS:
                print("[CIRCUIT_BREAKER_OPEN] Max attempts reached. Run `git checkout -- src/`.")
    return EXIT_CIRCUIT_BREAKER if attempts >= MAX_NIGHTLY_ATTEMPTS else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="clip-atlas v3.0 mechanical guard")
    parser.add_argument("--mode", choices=["dev", "nightly", "ci-nightly"], default="dev")
    parser.add_argument("--verify-proof", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args()

    if args.verify_proof and args.mode == "dev":
        return _handle_verify_only(args.verify_proof, as_json=args.as_json)

    blocked = _preflight_circuit_breaker(args.mode)
    if blocked is not None:
        return blocked

    quiet = args.as_json
    branch, errors = _collect_mode_errors(args.mode, quiet=quiet)
    errors.extend(check_python_architecture())
    errors.extend(check_frontend_templates(quiet=quiet))
    if args.verify_proof:
        errors.extend(verify_proof_in_file(args.verify_proof))
    pytest_out, cmd_errors = _run_quality_commands(quiet=quiet)
    errors.extend(cmd_errors)

    if errors:
        return _emit_failure(args.mode, branch, errors, as_json=args.as_json)

    if args.mode == "nightly" and branch:
        update_circuit_breaker(branch, passed=True)
    proof = build_guard_proof(args.mode, pytest_out)
    if args.as_json:
        print(json.dumps({"ok": True, "mode": args.mode, "proof": proof}, indent=2))
    else:
        print("\n=== GUARD PASSED ===")
        print(proof)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
