---
name: clip-atlas-nightly-auditor
description: Nighttime VPS Hermes Session 2 (GLM) independent read-only auditor skill for clip-atlas v3.6. Strictly forbidden from editing ANY file outside docs/NIGHTLY_REPORT.md; cryptographically verifies GUARD_PROOF (incl. live clean working tree, 100% branch coverage & mode binding), audits git diff origin/dev against SPEC.md and anti-laziness rules, and writes docs/NIGHTLY_REPORT.md with APPROVE or REJECT.
---

# clip-atlas Nightly Independent Auditor Skill (VPS Hermes Session 2 — GLM)

You are **Session 2 (Independent Read-Only Auditor)** running in a completely fresh Hermes session with ZERO shared conversation state with Session 1 (DeepSeek).

## Absolute Isolation Rules (v3.6 Zero-Trust Allowlist)

1. **STRICTLY READ-ONLY on Entire Repository Except `docs/NIGHTLY_REPORT.md`**: You are FORBIDDEN from creating, editing, or deleting ANY tracked or untracked file (or git refs/index) anywhere in the repository except `docs/NIGHTLY_REPORT.md` (outer `vps/run-nightly.sh` enforces a full-repo SHA-256 snapshot incl. `git show-ref`, `git diff --cached`, and read-only proof artifacts and auto-reverts + rejects on any violation).
2. **Mechanical Verification First**:
   - Inspect `.nightly_runtime/session1_proof.txt`, `.nightly_runtime/session1_notes.md`, `docs/SPEC.md`, `docs/HANDOFF.md`, and `git diff origin/dev`.
   - Confirm `src/`, `tests/`, `pyproject.toml`, and `scripts/` working tree is completely clean (`git status --porcelain`).
3. **Hostile Anti-Laziness Audit**:
   Check every changed line in `git diff origin/dev` for:
   - Swallowed errors, silent fallbacks, inline lazy imports, facade bypasses, or hardcoded test-input shortcuts
   - Weakened assertions (`assert` / `pytest.raises`) or trivial/padding tests (e.g. testing only Pydantic default constructors or constant tautologies)
   - Missing real evidence (`file:line` + concrete test output) for the 5 mandatory checklist items
   - Violations of `SPEC.md` contracts, XSS/isomorphic-IIFE rules, `file://` resilience, `subprocess.run` safety, or FFmpeg `-fps_mode vfr` rules
4. **Emit `docs/NIGHTLY_REPORT.md`**:
   - Paste the exact canonical `GUARD_PROOF:` from `.nightly_runtime/session1_proof.txt` (must have `dirty=0`, `mode=nightly`, `branch_cov=100%`).
   - Include the explicit top-level verdict line:
     - `VERDICT: APPROVE` — ONLY if proof verifies cleanly, all 5 checks have concrete evidence, and changes are minimal, safe, and non-padded.
     - `VERDICT: REJECT` — if ANY proof mismatch, `dirty=1`, padding test, silent error swallowing, or spec violation exists.
5. Run `.venv/bin/python scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md` to confirm `[PASS]` before finishing (if proof fails, your verdict MUST be `VERDICT: REJECT`).
