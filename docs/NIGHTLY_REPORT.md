# NIGHTLY_REPORT.md — 夜间独立审计与修复报告（v3.6, nightly/20261216-r2）

- **日期 / 分支**：2026-12-16 / `nightly/20261216-r2`（基于 `origin/dev` `696701f`，Session 1 提交 `8837857`）
- **终审结论（独占一行）**：

VERDICT: APPROVE

- **机器凭证（Session 1 canonical proof，经 `scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md` 验真通过）**：

`GUARD_PROOF: sha=8837857 | code_tree=3f592f8e408ef5ab | dirty=0 | mode=nightly | utc=2026-12-16T15:52:52Z | tests=78 | branch_cov=100% | sig=9c2b57ea9d55357d`

- **审计范围核验**：`git status --porcelain` 为空（干净树）；`git diff origin/dev --numstat` 共 5 文件：`src/clip_atlas/ingest/media.py` 14+4、`src/clip_atlas/ingest/subtitles.py` 2+1、`src/clip_atlas/render/builder.py` 3+1、`src/clip_atlas/render/templates/js/notes.js` 1+3（黄区合计 29 行 ≤ 150 上限）、`tests/unit/test_nightly_20261216_r2.py` 134+0（新增）。红区零触碰：`schema.py`、`tests/fixtures/`、`pyproject.toml`、`scripts/`、`.github/workflows/`、`vps/`、`style.css` 均无 diff。
- **备注**：`session1_notes.md` 顶部粘贴的 proof 行 utc=15:52:09Z 与 canonical 文件 `.nightly_runtime/session1_proof.txt`（utc=15:52:52Z）存在一次早期运行的时间戳差异；`.nightly_runtime/s1_guard.json` 与 canonical 文件逐字节一致，本报告以 canonical 文件为准，签名验证通过。

## 五项强制核查清单（文件路径 + 行号 + 实测输出）

1. **脏字幕输入（GBK / VTT 滚动去重 / ASS / 行尾符）**
   - 缺陷（已修复）：CR-only（`\r`）行尾字幕未规范化即交给 `pysubs2`，静默解析为 0 条 cue（空转写）。修复点：`src/clip_atlas/ingest/subtitles.py:211`（`normalized = text.replace("\r\n", "\n").replace("\r", "\n")` 后进入 `VTT_TIME_TAG_RE`/`VTT_CUE_TAG_RE` 预清洗与解析）。
   - 回归证据：`tests/unit/test_nightly_20261216_r2.py:59` 写入 CR-only SRT（`b"1\r00:00:00,500 --> 00:00:02,000\rHello\rWorld\r"`），断言 1 条 cue、500–2000ms、`text_primary == "Hello World"`，`is_bilingual is False`。
   - 既有 GBK 探测 / VTT 滚动去重 / ASS 清洗测试在 78 项全量中保持通过。
2. **跨平台路径与 `subprocess` 安全**
   - 全 diff 无 `subprocess` 调用改动；抽查确认外部调用仍为 `subprocess.run([...], encoding="utf-8", errors="replace", timeout=...)`（`src/clip_atlas/ingest/media.py:129-137`、`src/clip_atlas/analyze/keyframes.py:144-152`），无 `shell=True`、无 `os.path`。
   - 缺陷（已修复）：ffprobe 返回有限但巨大的数值（如 `"1e308"`）通过 `math.isfinite` 后在 `* 1000` / 除法比率处抛出未捕获 `OverflowError`，且 `1e308/1e-308` 比率产生 `inf` fps。修复点：`src/clip_atlas/ingest/media.py:41-43`（`_parse_fps` 对 `ratio` 二次 `isfinite`）、`:58-61`（`_parse_duration_ms` 对 `scaled` 二次 `isfinite`）、`:78-84`（`_extract_chapters` 对 `start_scaled`/`end_scaled` 二次 `isfinite`，越界 chapter 直接跳过）。
   - 回归证据：`tests/unit/test_nightly_20261216_r2.py:20-56` 覆盖 `_parse_duration_ms("1e308") == 0`、`_parse_fps("1e308/1e-308") is None`、越界 chapter 被丢弃（仅保留 `"Safe"`，`end_ms == 2500`），并以 mock `subprocess.run` 注入溢出 duration/fps/chapter 的 ffprobe payload 断言 `duration_ms == 0`、`fps is None`、`chapters == []` 无异常。
3. **`file://` 协议韧性（零 `crypto.subtle`、`localStorage` 降级、BigInt FNV-1a 同构）**
   - 缺陷（已修复）：`notes.js` 的 `readSavedNotes` 在持久化 payload 为合法 `{"stars":[]}` 时回退到内嵌 `atlas-user-notes` 星标，导致"取消全部星标"在导出 HTML 重载后失效（未取消状态被复活）。修复点：`src/clip_atlas/render/templates/js/notes.js:55-59`——`readSavedNotes` 直接返回 `sanitizeNotesPayload(JSON.parse(rawSaved))`，仅当存储缺失/不可读（`:55` falsy、`:59` catch）才回退内嵌星标；空 stars 视为合法持久化状态。
   - 安全校验未弱化：`sanitizeNotesPayload`（`notes.js:18-30`）仍强制非对象拒绝、`Number.isInteger && val >= 0` 白名单、`MAX_STARRED` 上限去重，符合 SPEC 4.5 对畸形批注 payload 的边界校验要求。`notes.js` 现 189 行（≤250 上限），仍为同构 IIFE，无 `innerHTML`/`eval`/`crypto.subtle` 等禁用 API。
   - 回归证据：`tests/unit/test_nightly_20261216_r2.py:100-134` 以 Node + `localStorage` stub 实测：内嵌 stars `[1,5]` → `toggleStar(1)`+`toggleStar(5)` 全部取消 → `afterClear == {"stars": []}` 且重载后 `reloaded == {"stars": []}`（真实 node 子进程断言）。既有 Node 同构 / FNV-1a 跨语言黄金向量 / 导出测试（`test_hardening_v32/33/35/36`、`test_fingerprint_cross_lang`）保持通过。
4. **单文件动态体积预算（≤2.5MB）、JSON 转义路径零泄露与 `clip-atlas audit`**
   - 缺陷（已修复）：`audit_html` 命名章节质量门禁用 `GENERIC_CHAPTER_RE.match(ch.title)` 匹配未 strip 的标题，空白填充的泛化标题（`"  Chapter 1  "`、`"\tSection 2\n"`）绕过 ≥50% 有效命名章节检查。修复点：`src/clip_atlas/render/builder.py:177-181`（`ch.title.strip() and not GENERIC_CHAPTER_RE.match(ch.title.strip())`，正则定义于 `builder.py:106`）。
   - 回归证据：`tests/unit/test_nightly_20261216_r2.py:70-97` 渲染干净文档先验证 `audit_html` 通过，再验证带 padding 的非泛化标题 `"  Intro  "` 仍通过，并断言 `"  Chapter 1  "` 与 `"\tSection 2\n"` 变体均抛 `AuditError`（`pytest.raises`）。
   - 既有体积预算分配器 / JSON `<`/`>`/`&` 转义 / 本机路径零泄露 / XSS 构造扫描测试（`test_ingest_and_analyze.py::test_analyze_video_static_fallback_audio_skip_and_budget_allocator`、`test_hardening_v36_hermes.py::test_audit_html_v36_user_notes_xss_and_single_segment_paths`）保持通过。
5. **`schema.py` 契约完整性与 Schema 快照一致性**
   - `git diff origin/dev -- src/clip_atlas/schema.py` 为空（红区零触碰）；`tests/fixtures/atlas_schema.snapshot.json` 无改动。`test_schema_snapshot_contract` 及 schema 引用完整性测试在全量 78 项中通过。diff 中四层隔离无新增静态/动态跨层导入，`pipeline.py`/`cli.py` 未被触碰。

## 新增回归测试（4 个非凑数边界测试，全部先 RED 后 GREEN）

| 测试 | 文件:行 | 边界 |
| :--- | :--- | :--- |
| `test_probe_media_rejects_overflowing_ffprobe_numbers` | `tests/unit/test_nightly_20261216_r2.py:20` | 有限但溢出的 ffprobe duration/fps/chapter 数值 |
| `test_cr_only_subtitle_line_endings_are_normalized` | `tests/unit/test_nightly_20261216_r2.py:59` | CR-only SRT 行尾符导致零 cue |
| `test_audit_html_rejects_whitespace_padded_generic_chapter_titles` | `tests/unit/test_nightly_20261216_r2.py:70` | 空白填充泛化章节标题绕过 audit 门禁 |
| `test_notes_unstar_all_persists_over_embedded_stars` | `tests/unit/test_nightly_20261216_r2.py:100` | 空 stars 持久化 vs 内嵌星标复活 |

覆盖率：Session 1 实测 `pytest --cov=clip_atlas --cov-branch --cov-fail-under=100 -q` → `78 passed`，`TOTAL 1335 stmts 0 miss 434 branch 0 BrPart = 100.00%`，与 proof `tests=78 | branch_cov=100%` 一致。Session 1 另附 `ruff check`（All checks passed）、`ruff format --check`（53 files already formatted）、`mypy src tests scripts`（Success: no issues found in 42 source files）全绿。

## 熔断 / 升级留给白天 Neon 的高风险项

- 无阻断项。备忘一条非阻断观察：`session1_notes.md` 所引 proof 时间戳与 canonical proof 文件存在 43 秒差异（早期运行残留），建议白天复核 Session 1 笔记生成时机，避免下次审计歧义。

## 独立审计者声明

- 本报告由 Session 2（GLM，独立会话）产出；对 `src/`、`tests/`、`scripts/`、git refs/index 严格只读，仅写 `docs/NIGHTLY_REPORT.md`。全仓 diff 逐行审查未发现吞异常、静默回退、惰性导入、门面绕过、硬编码测试捷径、断言弱化或凑数测试。
