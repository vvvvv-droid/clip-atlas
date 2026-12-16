# HANDOFF.md — clip-atlas v3.6 零漏洞硬化与零信任 Hermes 夜间边界交接

## 当前状态
- **阶段**: v3.5 基线镜像合入 + v3.6 全链路排雷、Playwright 真实浏览器 E2E 闭环与零信任 Hermes VPS 边界硬化完成
- **分支**: `dev`
- **验收基线**: `74 passed`（69 单元测试 + 5 Playwright 真实浏览器 E2E）｜**100.00% 语句覆盖率（1324/1324）与 100.00% 分支覆盖率（428/428）**（零 `# pragma: no cover`，双极端 PATH 环境 100% 环境无关）｜`ruff` 0 错｜`mypy --strict` 全仓（`src` + `tests` + `scripts`）0 错｜全 4 份 `.sh` 零 CRLF 且 `bash -n` 通过｜`scripts/**/*.py` 全部 ≤ 226L｜`js/*.js` 全部 ≤ 232L。
- **关键变更 (ADR)**:
  1. **合入 v3.5 性能硬化与模块化拆分**：完整镜像合入 `clip-atlas-v3.5-final-bugfixed-100cov-v2.zip`（含 `scripts/guard_checks/` 8 模块拆分、硬红线 `MAX_GUARD_MODULE_LINES = 260`、跨文档同步与前端契约门禁、18.1x pHash 去重与 2x 检索建索引提速、4 个运行时交互 Bug 修复）。
  2. **后端与审计零漏洞硬化 (`sources/local.py`, `ingest/media.py`, `ingest/subtitles.py`, `analyze/__init__.py`, `analyze/keyframes.py`, `analyze/segmenter.py`, `render/builder.py`, `cli.py`)**：
     - 字幕路径去重与同文双轨自动去重，杜绝重复字幕触发假双语自配对；
     - `ffprobe`/`ffmpeg` 全量拦截 `inf`/`nan`（消除 `OverflowError`）与 `OSError`，跳过 `attached_pic` 封面流；
     - 损坏 BOM 文件安全回退解码，空 BOM 报 `InputError`；
     - 通用内嵌章节名（`Chapter 1`）在有字幕时自动升级为字幕摘要标题，避免误触 `AuditError`；
     - `analyze_media` 终态走完整 Pydantic `AtlasDocument(...)` 校验，`finalize_keyframes` 无条件保证单调时间戳，`TEMPLATE_OVERHEAD_ESTIMATE` 上调至 65KB 并配单测锁死；
     - `audit_html` 补齐 `#atlas-user-notes` JSON/XSS 审计、内联 `<script>`/`on*=`/`data:image/svg+xml` 拦截与单段 POSIX 路径泄露（`/tmp/file`、`/etc/passwd`）检测。
  3. **前端零缺陷与干净离线导出 (`js/notes.js`, `js/player.js`, `js/search.js`, `js/views.js`, `style.css`)**：
     - `notes.js` 转义 `\u2028`/`\u2029`、导出前剥离浏览器扩展注入的外链 `<script>`/`<link>`/`<iframe>` 与非 strict 脚本、复位按钮/状态栏/隐藏态、修复空 `localStorage` 覆盖导入星标并延长 `revokeObjectURL` 至 60s；
     - `player.js` 护栏 `formatTimestamp(NaN/Infinity)`、纯字幕项目拖入 `.mp4` 优先按 MIME 识别 `<video>`、并发挂载令牌与旧 `mediaEl` 解绑防竞态、解码失败友好提示与 `beforeunload` 释放 Blob；
     - `search.js` 修复变长 Unicode 折叠（`İ`）产生空 `<mark>` 缺陷；`views.js` 补齐 0s 章节联动复位、安全整数校验与 `JSON.parse` 容错。
  4. **零信任 Hermes VPS 夜间边界与反绕过门禁 (`vps/run-nightly.sh`, `vps/setup-vps.sh`, `vps/register-cron.sh`, `scripts/pre-push.sh`, `scripts/guard.py`, `scripts/guard_checks/*.py`, `AGENTS.md`, `docs/*`, `skills/*`)**：
     - `vps/run-nightly.sh`：`env -u` 物理剥离 `GH_TOKEN`/跨会话密钥、`GIT_TERMINAL_PROMPT=0`、兜底 `GIT_AUTHOR_*`/`GIT_COMMITTER_*` 身份、`~/.clip-atlas-logs/nightly.lock` + `9>&-` + `timeout -k 30` 防 `flock` 永久死锁、外置 `CLIP_ATLAS_ATTEMPTS_FILE`、监控 `.git/config` 与 `.git/hooks/*`、push 强设 `core.hooksPath=/dev/null` 与清零重设 `credential.helper`、安全熔断回滚保留非夹具失败测试、Session 2 锁定证明只读并校验 `git show-ref`/`--cached`/防软链、兼容 Markdown 包裹的 `VERDICT` 正则、`curl -K -` 隐藏 Telegram Token + 超时控制、push 失败容错保证晨报必达；
     - `scripts/guard_checks/`：`--cov-fail-under=100` 硬红线、`nightly/*` 严格黄绿白名单、`--no-renames` 防夹具重命名、`ci-nightly` 强检干净树 + ≥1 commit + ≥2 新增测试 + `branch_cov=100%`、JSON 熔断输出、遵循 `DEV_BRANCH`、`js_lexer` 支持嵌套模板与 `${...}` 内正则字面量、`frontend.py` 封堵 `<SCRIPT>` 大小写与方括号/Reflect XSS、`py_imports`/`py_safety` 封堵模块别名/关键字动态导入/编排层动态导入/`shell=1`/`builtins.Exception`、`check_hermes_vps_boundaries()` 机械锁定 VPS 安全契约。
  5. **全量 Playwright E2E 与对抗回归 (`tests/e2e/test_browser_file_protocol.py`, `tests/unit/test_hardening_v36_hermes.py`)**：
     - 补齐播放联动高亮 + 拖回 0s 清高亮 + 跟随开关 + 快捷键、挂媒体/开剧照墙/注扩展外链后真实下载导出 HTML 并二次 `file://` 无 `localStorage` 打开验证星标持久化与 `audit_html` 通过、元数据未就绪连点防连跳竞态与坏媒体恢复等 5 项 E2E，以及全套 Hermes 对抗负向测试。
  6. **v3.6.1 夜间睡眠托管生产加固 (`vps/run-nightly.sh`, `vps/register-cron.sh`, `scripts/guard_checks/repo_sync.py`, `tests/unit/test_hardening_v36_hermes.py`)**：
     - 补齐异常退出必报警（`NOTIFIED` + 尾 15 行日志）、远程 Git/GitHub 硬超时与非交互保护（`timeout -k 15 120`/`60` + `http.lowSpeedLimit=1024` + `BatchMode=yes`）、多窗口槽位 `register-cron.sh`（`clip-atlas-v3-nightly:${SLOT}` + 覆写 `cron-last-${SLOT}.log`）、3-Strike 熔断失败测试自动推送 Escalation Draft PR、Session 1 失败或 0 提交跳过 Session 2 省 GLM Token（`S1_COMMITS`）、晨报附 `Diff Stat` / `Guard Failure` / `Audit Snippet`、一键暂停开关 `PAUSE_NIGHTLY` + 1024MB 磁盘预检 + 14 天旧本地 `nightly/*` 分支清理，并将全部 7 项新防线写入 `HERMES_VPS_CONTRACTS` 与正反单测锁死。

## 下一轮夜间审计焦点（供 VPS Hermes DeepSeek + GLM 参考）
1. 保持黄区修改严格 ≤ 150 行、严禁触碰红区与白名单外文件、新增任何分支必须同步保持 **100.00% 语句与分支覆盖率**。
2. 优先围绕真实长字幕（3000+ 行）、畸形 ASS/VTT 样式与复杂多章节重叠区间做边界压测，新增测试写入独立 `tests/unit/test_nightly_YYYYMMDD.py`。
3. 如准备推进 M2（`sources/ytdlp.py` / `sources/rss.py`），由白天 Antigravity 在 `dev` 立项开发，夜间仅做纯离线缺陷排雷与边界回归加固。

## 机械验证凭证
GUARD_PROOF: sha=a08200a | code_tree=5df5c0c0bf5e885e | dirty=0 | mode=dev | utc=2026-12-16T12:58:05Z | tests=74 | branch_cov=100% | sig=264caee041a81c64
