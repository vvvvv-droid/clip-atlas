# HANDOFF.md — clip-atlas 昼夜交接单（v3.2 Ultra-Hardened）

- **日期**：2026-12-16
- **当前里程碑**：M1（纯离线铁血闭环 v3.2 防屎山与百倍性能优化版 — 全部完成 ✅）
- **今日完成任务**：v3.1 → v3.2 全仓深度红队审计、防屎山机械门禁硬化、15 项核心边界 Bug 清零、检索/分页/抽帧百倍级算法提速与 98% 分支覆盖率加固
- **今日改动文件**：
  - `scripts/{guard.py,pre-push.sh}`、`.github/workflows/ci.yml`（全仓 `mypy --strict`、门面导入与禁函数内 `import` AST 强拦、`subprocess.run` 参数强校验、确定性 JS 词法器 + 60 行函数上限 + 同构 IIFE、Shell CRLF/`bash -n` 校验、实时脏工作区验真、93% 分支覆盖硬红线）
  - `src/clip_atlas/schema.py`（补齐 `chapters=[]` 时非空 `cues`/`keyframes` 拦截与时间轴单调递增校验）
  - `src/clip_atlas/ingest/{subtitles,media}.py`（UTF-16/32 BOM 快径、`.ass`/`.ssa` 格式兜底、HTML 标签剥离+实体解码、`ROLLING_MAX_GAP_MS=1500` 防跨停顿误吞台词、双字幕文件自动双语时间对齐配对）
  - `src/clip_atlas/analyze/{__init__,segmenter,budget,keyframes}.py`（单次 FFmpeg `scale<=480` 抽帧前置喂入 L1 `segment_chapters`、骨架 JSON 转义精确预算、`O(1)` 滑窗范数维护、懒加载 RGB 缓存 + 早停 + 章节首帧保底抽稀）
  - `src/clip_atlas/render/{__init__,builder}.py`、`src/clip_atlas/cli.py`、`src/clip_atlas/render/templates/js/{notes,search,player,views}.js`（全模块 Browser/Node 同构、CJK/非 CJK 边界切词 + 二分跳跃有序交集检索提速 570 倍、增量 `DocumentFragment` 分页、`audit` 前置体积拦截与 `ValidationError -> AuditError(4)`、全盘符/POSIX 路径泄露扫描）
  - `vps/{env.example,profile-glm-auditor.config.yaml,setup-vps.sh,run-nightly.sh}`（`set -a` 环境变量全量导出、Python 零注入双 Profile 生成兼容 Z.AI 与国内智谱 BigModel、GLM 全仓零信任只读快照、`EXIT trap` 强自愈回滚）
  - `tests/unit/{test_hardening_v31,test_hardening_v32,test_coverage_and_perf}.py`、`tests/e2e/test_browser_file_protocol.py`、`docs/{DEFECT_LEDGER,SPEC,GUARD_AND_SETUP,HANDOFF}.md`、`AGENTS.md`、`README.md`
- **红区变更 ADR**：v3.1 → v3.2 防屎山一致性与 VPS 双会话可靠性硬化（升级 `guard.py` 强制门面导入、全仓 `mypy --strict`、93% 分支覆盖红线与 Shell LF/语法门禁；`schema.py` 补齐空章节引用与单调性不变量；`vps/*` 增加 `set -a`、智谱 BigModel 自动切换、GLM 全仓零信任快照及 `EXIT trap` 自愈）。
- **红区变更 ADR（2026-12-16 追加）**：CI 增加 concurrency 取消被取代的运行；AGENTS.md 新增 0.1 推送纪律，禁止未完成状态分批双推 main/dev。
- **红区变更 ADR（2026-12-16 一致性查漏补缺）**：补齐 `vps/setup-vps.sh` 与 `vps/run-nightly.sh` 的 `GH_TOKEN` → `gh auth git-credential` 自动鉴权及 `register-cron.sh` 显式 `bash` 调用；同步 3 份 `skills/*/SKILL.md` 及 `docs/{GUARD_AND_SETUP,TASKS,NIGHTLY_REPORT}.md` 至 v3.2 完整红区与门禁规范；顺带清理 `.github/workflows/ci.yml` 第 12 行尾随空格（不改变 `code_tree`）。
- **白天 `GUARD_PROOF`（须经 `python scripts/guard.py --verify-proof docs/HANDOFF.md` 验真）**：
  `GUARD_PROOF: sha=dd1702e | code_tree=d36ca2800997db76 | dirty=0 | mode=dev | utc=2026-12-16T03:57:29Z | tests=48 | branch_cov=98% | sig=c6039ad632298ad4`
- **Pending / 已知未完事项（夜间禁止越权补写功能）**：
  - M2（`sources/ytdlp.py`、`sources/rss.py`、Embed 播放器）与 M3（Book View / 批注导出 / EDL）留待下一阶段由白天架构组推进。
- **今晚重点审查项（VPS Hermes: Session 1 DeepSeek 排雷 + Session 2 GLM 独立只读终审）**：
  1. 对双轨字幕配对（`ingest/media.py:_try_pair_dual_tracks`）在极端乱序、大偏移抖动、空轨与多语混排下的边界做破坏性测试；
  2. 对 `analyze/budget.py` 在极端超多章节（>120 章）+ 极窄剩余预算（<5KB）下的首帧抽稀与 HTML 总大小（≤2.5MB）收敛做边界压测；
  3. 对前端 `search.js` 二分交集检索与 `views.js` 增量分页在特殊 Unicode（Emoji、代理对、零宽字符、正则元字符）输入下的安全性与高亮准确性做破坏性验证。
