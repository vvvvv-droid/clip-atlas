---
name: clip-atlas-dayshift
description: Daytime Antigravity (Gemini 4 Neon) workflow for clip-atlas v3.0. Enforces the 30-second cold-start protocol, vertical-slice execution from docs/TASKS.md, red/yellow/green zone boundaries, ADR logging, and zero-deadlock code_tree GUARD_PROOF handoff into docs/HANDOFF.md.
---

# clip-atlas Dayshift Skill (Antigravity / Gemini 4 Neon)

## 1. 30-Second Cold-Start Protocol (Mandatory Before Editing Any Line)

1. Read `AGENTS.md`, `docs/SPEC.md`, `docs/TASKS.md`, `docs/HANDOFF.md`, and `docs/DEFECT_LEDGER.md`.
2. Run `python scripts/guard.py --mode dev` to verify the baseline is green.
3. Check if a `nightly/*` Draft PR exists from last night:
   - Verify its `docs/NIGHTLY_REPORT.md` using `python scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md`.
   - If approved and sound, merge with `git merge --no-ff` into `dev`, and log any recurring pattern into `docs/DEFECT_LEDGER.md`.

## 2. Vertical-Slice Execution Rules

- Pick **exactly one** task from `docs/TASKS.md` (M1 -> M2 -> M3).
- Respect strict 4-layer isolation (`sources/` -> `ingest/` -> `analyze/` -> `render/`); cross-layer data flows ONLY through `src/clip_atlas/schema.py`.
- Keep modules concise (`<= 350` lines Python, `cli.py <= 120`, `base.html <= 150`, `js/*.js <= 250`).
- Zero `innerHTML`, zero `shell=True`, zero hardcoded FFmpeg `-vsync`, zero `crypto.subtle`.

## 3. End-of-Day Handoff Protocol (Zero-Deadlock Proof Flow)

1. Commit all code and test changes on `dev` (working tree clean: `git status --porcelain` empty).
2. Run `python scripts/guard.py --mode dev` and copy the canonical v3 `GUARD_PROOF:` line (`dirty=0`, `code_tree=...`, `sig=...`).
3. Update `docs/HANDOFF.md` with:
   - Completed task + touched files
   - 1-sentence ADR for any Red-Zone edit (or `无`)
   - Exact `GUARD_PROOF:` line from step 2
   - Concrete tonight focus points for DeepSeek & GLM
4. Commit `docs/HANDOFF.md` (because `code_tree` hashes only `src/`, `tests/`, `pyproject.toml`, `scripts/guard.py`, committing `docs/HANDOFF.md` preserves 100% proof validity!).
5. Confirm `python scripts/guard.py --verify-proof docs/HANDOFF.md` prints `[PASS]`, then `git push origin dev`.
