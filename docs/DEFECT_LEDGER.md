# DEFECT_LEDGER.md — clip-atlas 安灯缺陷台账

> 精益铁律：**绝不修同一个 AI 犯的错两次**。每次夜间捕到共性 Bug 或复盘发现 AI 偷懒/漏检，登记于此并转化为永久门禁（`scripts/guard.py`）或回归测试（`tests/`）。

| ID | 日期 | 发现阶段 | 缺陷 / 偷懒现象 | 根因分类 | 永久机械对策 | 状态 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| D-001 | 2026-12-15 | v2.3 红队审计 | 提交 `HANDOFF.md`/`NIGHTLY_REPORT.md` 改变 `HEAD` 导致 `GUARD_PROOF` SHA 死锁 | 凭证锚点错误 | 升级为 `code_tree`（仅哈希代码/测试/依赖/门禁）+ `sig` + `--verify-proof` | Active |
| D-002 | 2026-12-15 | v2.3 红队审计 | `guard.py` 未拦截 `importlib.import_module` 跨层调用与多行/元组 `except Exception:` 吞异常 | AST 规则缺口 | `guard.py` v3.0 补齐动态导入与全量惰性语句块 AST 拦截（覆盖 `src/`+`tests/`） | Active |
| D-003 | 2026-12-15 | v2.3 红队审计 | CI 仅跑 `--mode dev`，未对 `nightly/*` 强制执行夜间红黄区门禁 | CI 分流缺失 | `ci.yml` 按分支自动分流至 `guard.py --mode ci-nightly --verify-proof` | Active |
| D-004 | 2026-12-15 | v2.3 红队审计 | `AtlasDocument` 漏检 `Keyframe.chapter_id` 及重复 ID；`compute_doc_id` 易因字幕重洗漂移 | 契约不变量缺口 | `schema.py` v1.1 补齐唯一性/引用完整性与指纹优先 `doc_id` | Active |
| D-005 | 2026-12-15 | v2.3 红队审计 | 固定 1.8MB 帧预算在长字幕场景下会顶破 2.5MB 总 HTML 上限 | 预算公式静态化 | 升级为动态剩余预算 `max(0, 2.5MB - overhead - 100KB)` | Active |
