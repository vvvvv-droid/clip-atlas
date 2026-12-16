# NIGHTLY_REPORT.md — 夜间独立审计与修复报告（v3.6）

- **日期 / 分支**：2026-12-16 / `nightly/20261216`
- **HEAD commit**：`0535a2e` — `fix(ingest,render): decode ASS hard-space escapes and harden HTML audit against entity/obfuscation XSS`
- **基线 (origin/dev)**：`696701f` — `docs(handoff): record ADR and dirty=0 GUARD_PROOF for v3.6.1 nightly hardening`
- **终审结论（必须独占一行，填写 `VERDICT: APPROVE` 或 `VERDICT: REJECT`）**：

VERDICT: APPROVE

- **机器凭证（必须由 `python scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md` 验真通过）**：
  `GUARD_PROOF: sha=0535a2e | code_tree=eaac10cfefb62fdd | dirty=0 | mode=nightly | utc=2026-12-16T14:57:54Z | tests=77 | branch_cov=100% | sig=b689c10d52f15dea`

## 独立验证摘要（Session 2 GLM，零共享会话状态）

| 检查项 | Session 1 声称 | Session 2 实测 | 结论 |
| :--- | :--- | :--- | :--- |
| `git status --porcelain` | dirty=0 | 空（完全干净） | ✅ 一致 |
| HEAD sha | 0535a2e | `0535a2e4e2db692366236740c18114f72534c6b9` | ✅ 一致 |
| `git diff origin/dev --stat` | 3 文件 / 69 行黄区 | subtitles.py +1, builder.py +41/−27, test_nightly_20261216.py +86 (新) | ✅ 一致 |
| 黄区变更总量 | ≤150 行 | 1+41+27 = 69 ≤ 150 | ✅ 合规 |
| pytest | 77 passed | `77 passed in 21.32s` | ✅ 一致 |
| branch coverage | 100% | 434/434 branches, 0 miss, 0 BrPart | ✅ 一致 |
| ruff | clean | `All checks passed!` | ✅ 一致 |
| mypy --strict | 42 files clean | `Success: no issues found in 42 source files` | ✅ 一致 |
| 反作弊扫描 | 无 noqa/type:ignore/Any | grep 确认 0 命中 | ✅ 合规 |

## 五项强制核查清单（必须附文件路径 + 行号 + 实测输出）

### 1. 脏字幕输入（GBK/时间轴倒挂/VTT 滚动去重/ASS 转义）

**修复**：ASS 硬空格转义 `\h` 此前未被 `_clean_text_lines` 归一化，导致 `Hello\hWorld` 字面保留而非变为 `Hello World`。

- **证据**：`src/clip_atlas/ingest/subtitles.py:85` — 新增 `.replace("\\h", " ")`，与既有 `:83` (`\N`→`\n`)、`:84` (`\n`→`\n`) 同链。GBK 探测 `:70-74`、滚动去重 `:108-119`（`ROLLING_MAX_GAP_MS` 间隔保护 `:114`）、双语拆分均未改动。
- **回归测试**：`tests/unit/test_nightly_20261216.py:31-43` `test_ass_hard_space_escape_is_cleaned_to_separator` — 写入含 `Hello\\hWorld` 的 ASS 文件，断言 `parse_subtitle_file` 输出 `["Hello World"]`。实测 `PASSED`。
- **既有覆盖**：`test_ingest_and_analyze.py::test_dirty_gbk_srt_cleaning_and_bilingual_split`、`::test_dirty_youtube_vtt_rolling_dedup` 继续通过；`subtitles.py` 覆盖率 160 stmts / 52 branches = 100%。

### 2. 跨平台路径与 `subprocess` 安全（无 `shell=True`、`timeout`、`errors="replace"`、`-fps_mode vfr`）

**无变更，仅核查**：本次 diff 不涉及任何 `subprocess` 调用或 FFmpeg 抽帧代码。

- **证据**：`git diff origin/dev -- src/` 仅触及 `ingest/subtitles.py` 与 `render/builder.py`，二者均无 `subprocess`/`os.path`/`shell=True`。`grep -rn "subprocess\|shell=True\|os\.path" src/clip_atlas/render/builder.py src/clip_atlas/ingest/subtitles.py` → 0 命中。
- **既有门禁**：`scripts/guard_checks/` AST 检测 `S602`/`PTH` 在全仓持续生效（guard.py nightly 模式通过）。FFmpeg `-fps_mode vfr` 逻辑位于 `analyze/keyframes.py`，未改动。

### 3. `file://` 协议韧性（零 `crypto.subtle`、`localStorage` 降级、BigInt FNV-1a 一致性）

**无变更，仅核查**：本次 diff 不涉及前端 JS。

- **证据**：`git diff origin/dev -- 'src/clip_atlas/render/templates/js/*.js'` → 空。5 个微模块（fingerprint/search/player/notes/views）未改动。
- **既有覆盖**：`tests/unit/test_fingerprint_cross_lang.py::test_fnv1a_cross_language_golden_vectors`（空/≤512KB/524288/524289/>512KB 五向量）继续通过。`src/clip_atlas/sources/local.py:29-57` FNV-1a 与 `render/templates/js/fingerprint.js:26-55` BigInt 实现一致。Node 同构测试（`test_hardening_v32/33/35/36`）+ Playwright E2E 继续通过。

### 4. 单文件动态体积预算（≤2.5MB）、JSON 转义路径零泄露与 `clip-atlas audit`

**修复**：`_check_markup_xss` 此前基于纯正则扫描，存在两类真实 XSS 绕过——(a) 未闭合 `<script>`/`<style>` 注入被接受（`SCRIPT_TAG_RE` 仅匹配闭合对）；(b) 属性 XSS 扫描器可被引号内 `>` 前置事件处理器、实体/控制字符混淆的 active URI scheme 绕过。

- **证据**：`src/clip_atlas/render/builder.py:144-169` — 新增 `_MarkupSafetyParser(HTMLParser)`（`convert_charrefs=True` 实体解码属性值），`handle_starttag` `:151-154` 对每个标签校验 `on*` 事件属性 `:162-163` 与 active URI scheme `:164-169`（`ACTIVE_URI_ATTRS` `:32-34` 含 `href/src/action/data/xlink:href/formaction/poster`；`URI_CONTROL_RE` `:39` 剥离 `\x00-\x20\u00a0` 控制字符后匹配 `ACTIVE_URI_SCHEME_RE` `:35-38`）。`handle_endtag` `:156-158` 维护 `block_depth`，`_check_markup_xss` `:172-177` 在 `parser.close()` 后检查 `block_depth != 0` 即拒绝未闭合/失配 `<script>/<style>`。
- **SPEC 对齐**：SPEC §5.2「无未闭合 `<script>` 注入」+ §4.5「全仓零 `innerHTML`/`eval`/`javascript:` URI」均被强化。`escape_json_for_html` `:97-105`（`<`/`>`/`&` → `\u003c`/`\u003e`/`\u0026`）未改动。`LOCAL_PATH_PATTERNS` `:81-93` 路径泄露扫描与 `EXTERNAL_REF_PATTERNS` `:41-80` 外链扫描均未改动。
- **回归测试**：`tests/unit/test_nightly_20261216.py:45-61` `test_audit_html_rejects_unbalanced_script_and_style_blocks`（5 变体：未闭合 `<script>`/`<style>`、失配 `</script>`、嵌套未闭合）；`:63-86` `test_audit_html_rejects_obfuscated_active_uri_and_quoted_event_attrs`（9 恶意变体：`&#106;avascript:`/`&colon;`/`&#x6a;`/`\t`混淆/`&#100;ata:text/html`/引号内 `>` 前置 `onclick`/`xlink:href`/`formaction` + 3 安全变体 `https://`/相对路径/`data:image/png`）。实测 `PASSED`。
- **覆盖率**：`builder.py` 135 stmts / 50 branches = 100%，新代码全覆盖。

### 5. `schema.py` 契约完整性与 Schema 快照一致性

**无变更，仅核查**：`schema.py` 为红区文件，本次 diff 未触及。

- **证据**：`git diff origin/dev -- src/clip_atlas/schema.py` → 空。`schema.py` 覆盖率 144 stmts / 46 branches = 100%（`check_monotonic_cues` `:82-95`、`check_referential_integrity` `:154-196` 全分支覆盖）。
- **Schema 快照**：`tests/fixtures/atlas_schema.snapshot.json` 未改动（`git diff origin/dev -- tests/fixtures/` → 空，仅 `tests/unit/test_nightly_20261216.py` 新增）。
- **既有覆盖**：`test_schema_and_sources.py`、`test_hardening_v32.py::test_schema_empty_chapters_dangling_ref_and_monotonic_order` 继续通过。

## 新增回归测试（至少 2 个非凑数边界测试，附分支覆盖率变化）

| 测试函数 | 文件:行 | 验证内容 | 修复前状态 | 修复后 |
| :--- | :--- | :--- | :--- | :--- |
| `test_ass_hard_space_escape_is_cleaned_to_separator` | `tests/unit/test_nightly_20261216.py:31` | ASS `\h` 硬空格归一化 | RED | GREEN |
| `test_audit_html_rejects_unbalanced_script_and_style_blocks` | `tests/unit/test_nightly_20261216.py:45` | 未闭合/失配 `<script>`/`<style>` 注入拦截 | RED | GREEN |
| `test_audit_html_rejects_obfuscated_active_uri_and_quoted_event_attrs` | `tests/unit/test_nightly_20261216.py:63` | 实体/控制字符混淆 active URI + 引号内 `>` 前置事件属性拦截 | RED | GREEN |

- 3 个测试函数（≥ 2 要求），5 个 `assert`/`pytest.raises` 行，均验证真实行为而非构造函数默认值或常量恒真。
- 分支覆盖率维持 100%（434/434），新代码 0 未覆盖分支。

## 反偷懒 / 反作弊扫描

- **吞异常**：diff 中无任何 `try/except`，`_MarkupSafetyParser` 直接 `raise AuditError`。✅
- **静默降级**：`.replace("\\h", " ")` 为确定性归一化，非 fallback。✅
- **懒加载/门面绕过**：`from html.parser import HTMLParser` 为顶层导入 `builder.py:7`；`errors`/`schema` 均通过既有门面导入。✅
- **弱化断言**：测试用 `pytest.raises(AuditError)` + `assert ... == ...`，无 `assert True`/`assert 1`。✅
- **凑数测试**：3 个测试均验证修复前 RED 的真实边界行为。✅
- **`# type: ignore`/`# noqa`/`# pragma: no cover`/`: Any`**：grep 确认 0 命中。✅

## 熔断 / 升级留给白天 Neon 的高风险项

- 无。本次夜间修复 69 行黄区变更（≤ 150 上限），2 个真实 Bug（ASS `\h` + HTML audit XSS 绕过）均已附带 RED→GREEN 回归测试，全仓 77 测试 / 100% 分支覆盖 / ruff / mypy --strict 全绿。
