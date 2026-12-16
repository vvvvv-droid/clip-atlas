# HANDOFF.md — clip-atlas v3.4 架构交接与审计凭证

## 当前状态
- **阶段**: v3.4 自我推翻红队审查与强一致性防屎山硬化完成
- **分支**: `dev`
- **关键变更 (ADR)**:
  1. **单一真相源（SSOT）收敛 (`schema.py`, `budget.py`, `keyframes.py`, `builder.py`, `local.py`, `cli.py`, `subtitles.py`, `segmenter.py`)**: 将跨层重复的 `MAX_HTML_BYTES`、`SUBTITLE_EXTS`、`HTML_JSON_ESCAPE_CHARS`、`CJK_CHAR_RANGE` 统一收敛到 `schema.py`；将 3 处重复的均匀采样公式收敛为 `budget.py:uniform_sample_indices`。
  2. **离线审计零误报 + 路径泄露补盲 (`render/builder.py`)**: 外链扫描剥离惰性 `<script id="atlas-data">` JSON（消除字幕提及 `url(https://...)` 时误报崩溃），路径泄露正则新增 Windows POSIX 路径（`C:/...`）与 macOS `/Volumes/`、`/etc/` 拦截。
  3. **门禁 v3.4 深层防屎山 (`scripts/guard.py`)**:
     - JS 词法器剥离模板字符串时保留 `${...}` 表达式供安全规则扫描，封堵模板插值藏 `eval()`/`innerHTML` 绕过；
     - 新增 JS 跨模块契约静态检查（`CA.<mod>.<member>` 必须匹配对应模块导出表）；
     - 新增 `src/clip_atlas/<layer>/*.py` 孤儿 Python 模块拦截；
     - 新增 `style.css <= 350` 行上限与 `scripts/guard.py` 自身 `tokenize` 注释反作弊 + AST 安全自检。
  4. **宪法与技能同步**: `AGENTS.md`、`skills/*/SKILL.md`、`vps/*.sh` 全量对齐 v3.4。
  5. **永久回归沉淀**: 新增 `tests/unit/test_hardening_v34.py`，单元测试增至 53 项（分支覆盖率 98%）。
  6. **本地架构收口 ADR (`scripts/guard.py`, `scripts/guard_checks/*`, `pyproject.toml`, `AGENTS.md`, `tests/unit/test_schema_snapshot_and_guard_split.py`)**: 将 `scripts/guard.py` 拆分为薄入口与 `scripts/guard_checks/{__init__,py_arch,py_safety,frontend,git_ops,proof}.py`（全模块 ≤ 350 行且保留顶层重导出），将 `CODE_TREE_TARGETS` 升级为 `"scripts"`、`RED_ZONE_PREFIXES` 新增 `"scripts/"`、`mypy` 覆盖全 `scripts`，并新增 `AtlasDocument.model_json_schema()` 快照契约与门禁拆分守护测试（同步固化三不原则）。

## 下一轮夜间审计焦点
1. 在含 Playwright Chromium 的环境中执行 `tests/e2e/test_browser_file_protocol.py` 全量真实浏览器交互回归。
2. 审查后续 `sources/` 扩展（Web/RSS 适配器）接入时的 `source_url` 协议白名单与 `audit_html` 离线隔离边界。

## 机械验证凭证
GUARD_PROOF: sha=c202f25 | code_tree=e4ef42eed7700c5f | dirty=0 | mode=dev | utc=2026-12-16T10:38:31Z | tests=53 | branch_cov=98% | sig=c95fce09f1241607
