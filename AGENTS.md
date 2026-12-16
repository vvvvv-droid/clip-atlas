# AGENTS.md — clip-atlas 双 Agent 昼夜协同宪法（v3.6 零信任夜间边界与 100% 覆盖硬化版）

**适用范围**：本文件为 `clip-atlas` 仓库最高工程宪法（【红区】只读文件）。所有本地与远程 AI Coding Agent（白天本地 Antigravity / Neon，夜间 Linux VPS Hermes 调度的 DeepSeek 与 GLM）必须无条件遵守。所有红线均由 `scripts/guard.py`（底层模块位于 `scripts/guard_checks/`）与 `vps/run-nightly.sh` 双重机械执法，违规即硬拦。

---

## 0. 新模型接手 30 秒冷启动协议（Cold-Start Protocol）

在修改仓库第一行代码之前，**必须**依次完成：

1. 通读 `AGENTS.md`、`docs/SPEC.md`、`docs/HANDOFF.md` 与 `docs/DEFECT_LEDGER.md`；
2. 运行 `python scripts/guard.py --mode dev` 确认当前基线绿灯；
3. 白天接手时如存在昨夜 `nightly/*` Draft PR，先执行 `python scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md` 机检验真再审 diff。

---

## 0.1 推送纪律（2026-12-16 CI 失败邮件轰炸事故后新增）

1. **禁止把未完成状态分批推 `main`/`dev`**：多文件改动先在本地全部完成并跑 `python scripts/guard.py --mode dev` 全绿，再一次性推送；中间状态只许推临时分支（不触发 CI 邮件的分支名）。
2. **guard 规则升级必须与代码修复同一提交**：先升级门禁、后补代码必然让中间提交 CI 全红。
3. **双分支同步只许 PR 合并**：禁止两个子任务并行分别往 main 与 dev 双推；先推一个分支全绿，再用 PR 同步另一分支。
4. **推送后只认最终 CI**：失败先本地复现定位，禁止靠连续推送试错。

## 1. 昼夜分工与物理隔离模型

| 角色 | 运行环境 | 模型 / Profile | 分支权限 | 核心职责 |
| :--- | :--- | :--- | :--- | :--- |
| **白天架构执行组** | 本地 Windows (Antigravity) | Gemini 4 Neon | `dev`（里程碑合入 `main`） | 垂直切片开发、维护契约与 `docs/HANDOFF.md`、将重复缺陷沉淀入 `docs/DEFECT_LEDGER.md` |
| **夜间排雷组（Session 1）** | Linux VPS (Hermes) | DeepSeek (`clip-atlas-deepseek`) | 仅限 `nightly/YYYYMMDD(-rN)` | 5 项边界破坏性测试、TDD 复现并最小化修 Bug、提交 commit 并产出 `code_tree` 签名凭证 |
| **夜间审计组（Session 2）** | Linux VPS (Hermes 独立 Profile) | GLM (`clip-atlas-glm`) | 仅限写 `docs/NIGHTLY_REPORT.md`（对 `src/`、`tests/` 物理只读） | 机检 `GUARD_PROOF`、逐行审查 `git diff origin/dev`、判 `VERDICT: APPROVE` / `REJECT` |
| **外层确定性编排器** | Linux VPS (`vps/run-nightly.sh`) | 纯 Bash + `guard.py` | 控制 `git` / `gh` / 回滚 | `flock` 防并发、3 轮熔断强回滚 `src/`、拦截 Session 2 越权改码、仅全绿开 Draft PR + 推晨报 |

### 强制分支与零死锁凭证规则（v3.6 零信任全覆盖）

1. **零死锁 `code_tree` 凭证**：`GUARD_PROOF` 绑定 `code_tree = sha256(HEAD:src + HEAD:tests + HEAD:pyproject.toml + HEAD:scripts)` 与签名 `sig`。因此将 `GUARD_PROOF` 写入 `docs/HANDOFF.md` 或 `docs/NIGHTLY_REPORT.md` 后再提交文档 commit，**绝不会破坏 `code_tree` 一致性**，且整棵 `scripts/`（含 `scripts/guard_checks/`）全部纳入防篡改哈希。
2. **机检验真替代肉眼核对**：交接与 CI 统一调用 `python scripts/guard.py --verify-proof <doc>` 验证 `dirty=0`、`sig` 签名与当前 `code_tree` 完全一致。
3. **物理读写与凭据零信任隔离（外层脚本硬执法）**：`vps/run-nightly.sh` 启动 Session 1/2 时通过 `env -u GH_TOKEN ... GIT_TERMINAL_PROMPT=0` 物理剥离 GitHub 推送凭据与跨会话密钥，将熔断状态文件外置至 `CLIP_ATLAS_ATTEMPTS_FILE`；在 Session 2（GLM）前锁定凭证文件只读 (`chmod a-w`) 并前后计算全仓（除 `docs/NIGHTLY_REPORT.md` 外）+ `git show-ref` + `git diff --cached` + 凭证哈希；一旦 GLM 越权改码/动 refs，脚本直接 `git reset --hard` 并判 `REJECT`。
4. **严格夜间白名单与禁止零产出机械拦截**：`nightly`/`ci-nightly` 模式实行严格白名单（仅允许修改黄区 `src/clip_atlas/` 与绿区 `tests/`、`docs/NIGHTLY_REPORT.md`、`docs/CHANGELOG.md`、`docs/DEFECT_LEDGER.md`），任何越界文件、`tests/fixtures/` 重命名/篡改、零提交或新增测试不足 2 个均直接 `GUARD FAILED`。

---

## 2. 三色防区（机械强边界，同时覆盖已跟踪与未跟踪文件）

### 【红区】夜间绝对禁写；白天修改须在 `docs/HANDOFF.md` 登记 1 句 ADR

- `AGENTS.md`、`pyproject.toml`、`.gitattributes`、`.editorconfig`、`.gitignore`
- `scripts/**`、`docs/SPEC.md`、`docs/TASKS.md`、`docs/HANDOFF.md`、`docs/GUARD_AND_SETUP.md`
- `src/clip_atlas/schema.py`、`src/clip_atlas/errors.py`、`src/clip_atlas/render/templates/style.css`
- `.github/workflows/**`、`vps/**`、`skills/**`
- `tests/fixtures/` 中**已存在**的黄金夹具与 Schema 快照（夜间只许新增，禁改禁删）

### 【黄区】受控修改（夜间仅限最小化修 Bug）

- `src/clip_atlas/{sources,ingest,analyze,render/builder.py,pipeline.py,cli.py}`
- `src/clip_atlas/render/templates/base.html`（≤ 150 行）、`js/*.js`（≤ 250 行/文件）
- **夜间硬上限**：黄区变更总量（`added + deleted` 含未跟踪新文件）**≤ 150 行**，且每个修复必须附带回归测试。

### 【绿区】自由增补区

- `tests/`（只许新增或增强测试，禁删测试函数且**禁净减少 `assert` 数量**）
- `docs/NIGHTLY_REPORT.md`、`docs/CHANGELOG.md`、`docs/DEFECT_LEDGER.md`

---

## 3. 代码风格与架构铁律

1. **四层绝对隔离与门面约束（AST 机械强制，含动态导入）**：`sources/` → `ingest/` → `analyze/` → `render/` 严禁任何静态、相对或动态（`importlib.import_module` / `__import__`）跨层或向上导入；`pipeline.py` 与 `cli.py` 仅允许通过各层 `__init__.__all__` 门面导入且禁止函数内懒加载 `import`；层间通信仅通过 `schema.py`。
2. **Python 复杂度与全仓静态类型**：普通模块 ≤ 350 行（`scripts/**/*.py` 硬上限 260 行，拆分时保留 ≥ 90 行余量），`cli.py` ≤ 120 行，函数 ≤ 60 行（测试文件 ≤ 400 行、测试函数 ≤ 85 行）；Ruff `C90 ≤ 10`、`PLR0913 ≤ 5`、`PLR0915 ≤ 50`、`PLR0912 ≤ 12`、`PTH` 禁 `os.path`、`S602` 禁 `shell=True`、`T20` 禁业务层 `print()`；全仓（`src` + `tests` + `scripts`）强制 `mypy --strict` + 零 `Any` + **100% 语句与分支覆盖率**。
3. **跨平台、Shell LF 与 FFmpeg 9.0+**：全仓 UTF-8 + LF（`.sh` 严禁 `\r` CRLF 并经 `bash -n` 校验）；所有外部调用必须使用 `subprocess.run([...], encoding="utf-8", errors="replace", timeout=...)`（AST 强检）；抽帧默认 `-fps_mode vfr`（仅 FFmpeg < 5.1 回退 `-vsync vfr`）。
4. **前端零 XSS、高性能交互、Browser/Node 同构与 `file://` 韧性**：5 个微模块（`fingerprint` → `search` → `player` → `notes` → `views`，各 ≤ 250 行，单函数 ≤ 60 行）以 `"use strict";` + 同构 IIFE（同时兼容 `window.ClipAtlas` 与 `globalThis.ClipAtlas`）导出；采用事件委托、懒建检索索引、懒渲染关键帧墙、rAF 节流播放同步与二分高亮定位；严禁 `innerHTML` / `outerHTML=` / `srcdoc` / `insertAdjacentHTML` / `createContextualFragment` / `document.write` / `eval` / `Function` / `DOMParser` / 字符串 `setTimeout` / `.on*=` / `setAttribute("on...")` / `javascript:` URI / `crypto.subtle` / `var` / `==` / `console.log`。
5. **三不防屎山铁律**：
   - **不堆超长模块**：任何 `src/` 模块超 350 行或 `scripts/` 模块超 260 行立即按单一职责拆分并保留合理余量；
   - **不留孤儿代码**：`src/clip_atlas/<layer>/` 与 `scripts/guard_checks/` 均由 AST 自动化检测孤儿模块，未被引用的文件直接阻断 CI；
   - **不漂移单一真相源（SSOT）**：契约常量统一归口 `schema.py`，契约结构由 `tests/fixtures/atlas_schema.snapshot.json` 锁死。

---

## 4. 反偷懒、反作弊与 3 轮硬熔断

1. **全仓 AST 反作弊（覆盖 `src/`、`tests/` 与 `scripts/`）**：拦截裸 `except:`、单行/多行/元组吞异常（`except (Exception, ValueError): ...`）、测试中 `assert True`/`assert 1`/`assert not False`、`pytest.mark.skip/xfail`、`# type: ignore`/`# noqa`/`# fmt: off`/`# pragma: no cover`，以及 Diff 中删减测试函数或净减少 `assert` 断言。
2. **5 项强制核查与禁止零产出**：夜间巡检必须附文件路径 + 行号 + 实测输出，无 Bug 时至少补 2 个非凑数边界回归测试。
3. **前置 3 轮物理硬熔断**：`guard.py --mode nightly` 启动即检查熔断状态文件（`CLIP_ATLAS_ATTEMPTS_FILE`，默认 `.nightly_attempts.json`），达 `3/3` 直接以退出码 `5`（`CIRCUIT_BREAKER_OPEN`）硬拒，由 `vps/run-nightly.sh` 强制回滚 `src/` 并保留失败测试用例。
4. **安灯缺陷台账闭环**：每次夜间抓到的共性缺陷或 AI 偷懒行为，次日复盘必须登记至 `docs/DEFECT_LEDGER.md` 并转化为永久测试或门禁规则。
