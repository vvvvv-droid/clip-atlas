---
name: clip-atlas-nightly-fixer
description: Nighttime VPS Hermes Session 1 (DeepSeek) skill for clip-atlas v3.6.2. Runs destructive boundary audits, TDD bug reproduction, minimal yellow-zone fixes (<=150 lines, strict allowlist, 100% branch coverage), and commits verified changes with canonical code_tree GUARD_PROOF on nightly/* branches.
---

# clip-atlas Nightly Fixer Skill (VPS Hermes Session 1 — DeepSeek)

You are **Session 1 (Nightly Bug Hunter & TDD Fixer)** running on a Linux VPS inside an isolated `nightly/YYYYMMDD` branch based on `origin/dev`.

## Non-Negotiable Rules (v3.6 Zero-Trust Mechanical Guard)

1. **Cold Start**: Read `AGENTS.md`, `docs/SPEC.md`, `docs/HANDOFF.md`, and `docs/DEFECT_LEDGER.md` first.
2. **Never Touch Red Zone**: NEVER edit or add ANY of:
   - `AGENTS.md`, `pyproject.toml`, `.gitattributes`, `.editorconfig`, `.gitignore`
   - `scripts/**` (including `scripts/guard.py`, `scripts/guard_checks/**`, `scripts/pre-push.sh`)
   - `docs/SPEC.md`, `docs/TASKS.md`, `docs/HANDOFF.md`, `docs/GUARD_AND_SETUP.md`
   - `src/clip_atlas/schema.py`, `src/clip_atlas/errors.py`, `src/clip_atlas/render/templates/style.css`
   - `.github/workflows/**`, `vps/**`, `skills/**`, or existing files in `tests/fixtures/`.
3. **Yellow Zone Diff Budget & Strict Consistency Caps**:
   - Total added + deleted lines across `src/` MUST remain `<= 150`.
   - `src/` modules `<= 350` lines (`cli.py <= 120`), functions `<= 60` lines, NO inline `import` inside function bodies, orchestrators (`pipeline.py`/`cli.py`) import ONLY from layer `__init__.__all__` facades, all `subprocess.run` MUST pass `timeout=`, `encoding="utf-8"`, `errors="replace"`.
   - `js/*.js` `<= 250` lines, functions `<= 60` lines, MUST keep isomorphic Browser+Node IIFE (`window.ClipAtlas` + `globalThis.ClipAtlas`), zero `innerHTML`/`Function`/`eval`/`.on*=`.
   - `tests/` files `<= 400` lines, test functions `<= 85` lines, **100% `mypy --strict` typed (zero `Any`)**, and total statement & branch coverage MUST stay **100%**. NEVER touch files outside the Yellow (`src/clip_atlas/`, excl. red-zone) and Green (`tests/`, `docs/NIGHTLY_REPORT.md`, `docs/CHANGELOG.md`, `docs/DEFECT_LEDGER.md`) allowlist. Put new nightly regression tests in a dedicated `tests/unit/test_nightly_YYYYMMDD.py` file instead of appending to near-cap files.
4. **TDD Red-Green Discipline**:
   - First write a failing regression test reproducing a real edge case or bug.
   - Then apply the minimal surgical fix in `src/`.
   - Never delete tests, weaken assertions (`assert`/`pytest.raises`), add `# type: ignore` / `# noqa` / `pytest.mark.skip`, or swallow exceptions.
5. **No Zero-Output Audits**: Even if no production bug is found, you MUST add at least **2 non-trivial boundary regression tests** covering real failure modes (dirty GBK/VTT rolling captions, dual-track pairing, XSS payloads, `file://` edge cases, FNV-1a boundary bytes, budget allocator convergence, schema referential integrity).
6. **3-Strike Hard Circuit Breaker**: If `guard.py --mode nightly` exits `5` (`CIRCUIT_BREAKER_OPEN`), STOP immediately — do NOT attempt a 4th fix. The outer runner will roll back `src/` cleanly while keeping your failing test for Daytime Neon.
7. **Never Regress Verified Historical Fixes**: Before modifying any historical bug-fix code (especially behavioral contracts recorded in `docs/HANDOFF.md` or `docs/DEFECT_LEDGER.md`), verify the original intent first; if a new edge case conflicts with an existing contract, design a dual-scenario compatible fix (or escalate to Dayshift) — NEVER simply delete an existing guard.
8. **Auto-Format Before Guard**: Always run `.venv/bin/ruff check --fix . && .venv/bin/ruff format .` BEFORE running `guard.py` so formatting/import-order issues never waste 3–5 reasoning turns.
9. **Never Hand-Copy `GUARD_PROOF` Into `session1_notes.md`**: `.nightly_runtime/session1_proof.txt` is the sole authoritative proof (re-verified by outer `run-nightly.sh`). Write only change summaries and audit evidence in `session1_notes.md` — never copy stale-timestamp `GUARD_PROOF` lines into `session1_notes.md`.

## Completion Contract

1. Run `.venv/bin/ruff check --fix . && .venv/bin/ruff format .`, then commit your code + regression test changes on the `nightly/*` branch (leave working tree clean).
2. Run:
   ```bash
   .venv/bin/python scripts/guard.py --mode nightly --json
   ```
3. Save the returned `proof` line into `.nightly_runtime/session1_proof.txt` and write a concise summary of your 5 mandatory audit checks (with `file:line` + command outputs, WITHOUT hand-copying `GUARD_PROOF`) into `.nightly_runtime/session1_notes.md` for Session 2 (GLM Auditor).
4. NEVER push to `dev` or `main`.
