---
name: clip-atlas-dayshift
description: Daytime Antigravity (Gemini 4 Neon) workflow for clip-atlas v3.6. Enforces the 30-second cold-start protocol, §0.1 push discipline, vertical-slice execution from docs/TASKS.md, red/yellow/green zone boundaries, ADR logging, 100% branch coverage, and zero-deadlock code_tree GUARD_PROOF handoff into docs/HANDOFF.md.
---

# clip-atlas Dayshift Skill (Antigravity / Gemini 4 Neon)

## 1. 30-Second Cold-Start Protocol (Mandatory Before Editing Any Line)

1. Read `AGENTS.md` (including §0.1 Push Discipline), `docs/SPEC.md`, `docs/TASKS.md`, `docs/HANDOFF.md`, and `docs/DEFECT_LEDGER.md`.
2. Run `python scripts/guard.py --mode dev` and `python scripts/guard.py --verify-proof docs/HANDOFF.md` to verify the baseline is green.
3. Check if a `nightly/*` Draft PR exists from last night:
   - Verify its `docs/NIGHTLY_REPORT.md` using `python scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md`.
   - If approved and sound, merge with `git merge --no-ff` into `dev`, and log any recurring pattern into `docs/DEFECT_LEDGER.md`.

## 2. Vertical-Slice Execution Rules

- Pick **exactly one** task from `docs/TASKS.md` (M1 -> M2 -> M3).
- Respect strict 4-layer isolation (`sources/` -> `ingest/` -> `analyze/` -> `render/`); cross-layer data flows ONLY through `src/clip_atlas/schema.py`, and `pipeline.py`/`cli.py` import ONLY via layer `__init__.__all__` facades (no inline function-body `import`).
- Keep modules concise (`<= 350` lines Python, `scripts/**/*.py <= 260`, `cli.py <= 120`, functions `<= 60`, `tests/ <= 400` & test funcs `<= 85`, `base.html <= 150`, `style.css <= 350`, `js/*.js <= 250` & JS funcs `<= 60`, all `js/*.js` Browser+Node isomorphic IIFE).
- Full-repo `mypy --strict` (`src/` + `tests/` + `scripts/`), **100% statement & branch coverage**, LF-only `.sh`, zero `innerHTML`/`Function`, zero `shell=True`, mandatory `subprocess.run(..., timeout=, encoding="utf-8", errors="replace")`, zero hardcoded FFmpeg `-vsync`, zero `crypto.subtle`.

## 3. End-of-Day Handoff & §0.1 Push Discipline (Zero-Deadlock Proof Flow)

1. Finish ALL changes locally (including pairing any `scripts/guard_checks/` rule upgrades with matching code fixes in the SAME commit) until `git status --porcelain` is clean and `python scripts/guard.py --mode dev` is 100% green (`dirty=0`).
2. Copy the canonical `GUARD_PROOF:` line (`dirty=0`, `code_tree=...`, `sig=...`) into `docs/HANDOFF.md` along with completed task, touched files, 1-sentence ADR for any Red-Zone edit, and tonight's focus points for DeepSeek & GLM.
3. Commit `docs/HANDOFF.md` (safe because `code_tree` hashes only `src/`, `tests/`, `pyproject.toml`, `scripts/`) and confirm `python scripts/guard.py --verify-proof docs/HANDOFF.md` prints `[PASS]`.
4. **Push Discipline (§0.1)**: Push once to a single branch (`dev`), never batch-push incomplete intermediate commits to `main`/`dev`, never parallel-push both branches (sync `main` via PR after CI passes), and never use repeated pushes to debug CI failures.
