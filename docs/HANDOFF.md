# HANDOFF.md — clip-atlas v3.6 零漏洞硬化与零信任 Hermes 夜间边界交接

## 当前状态
- **阶段**: M2 v0.2 网页直出、Podcasting 2.0 RSS、三态智能播放降级与桌面安装包可行性评估已完工并实测验收
- **分支**: `dev`
- **验收基线**: `142 passed`（133 单元测试 + 9 Playwright 真实浏览器 `file://` & `http://127.0.0.1` E2E）｜**100.00% 语句覆盖率与 100.00% 分支覆盖率**（零 `# pragma: no cover`）｜`ruff check` / `ruff format --check` 0 错｜`mypy --strict` 全仓（`src` + `tests` + `scripts`）0 错｜`base.html` 77L、`style.css` 142L、`js/*.js` 全部 ≤ 249L、`cli.py` 118L。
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
  7. **v3.6.2 整合 PR #4/#5 与 4 项安全/回归整改 + Hermes 模板 v12 加固 (`render/builder.py`, `render/templates/js/notes.js`, `ingest/media.py`, `ingest/subtitles.py`, `vps/profile-*.config.yaml`, `skills/clip-atlas-nightly-fixer/SKILL.md`, `scripts/guard_checks/repo_sync.py`, `tests/unit/test_hardening_v362.py`)**：
     - `_MarkupSafetyParser` 用严格标签栈 `open_blocks: list[str]` 替代整型计数，封堵 `</script><script>` 与 `<script></style>` 绕过，保留 HTML 实体解码后 `ACTIVE_URI_ATTRS` / `on*` 拦截，并吸收空白包裹通用章节名拦截；
     - `notes.js` 引入 `embeddedSig` 签名（仅存于 `localStorage`/`memoryStore`，不污染导出 `#atlas-user-notes`），同时兼容“旧空缓存/不同导入文档吸收内嵌星标”与“用户在当前文档主动清空全部星标刷新不复活”双场景；
     - `ingest/media.py` 补齐 `MAX_FPS = 1000.0` / `MAX_DURATION_MS = 3_600_000_000` 上限、拒绝 `bool` 数值注入、安全保留显式 `"end_time": null` 章节；`ingest/subtitles.py` 统一吸收 ASS `\h` 硬空格与旧版 Mac `\r` 换行清洗；
     - 红区受控更新：两份 `vps/profile-*.config.yaml` 顶部补齐 `_config_version: 12`（零改动占位符，保留 `vps/setup-vps.sh` 对 `.env` 中 `deepseek-flash` / `glm-5.3-flash` 的覆盖并用真实脚本单测锁死），`skills/clip-atlas-nightly-fixer/SKILL.md` 固化 3 条反回退/预格式化/禁手抄凭证铁律，`scripts/guard_checks/repo_sync.py` 机械锁死 `_config_version: 12` 契约，所有回归与正反门禁单测落位独立文件 `tests/unit/test_hardening_v362.py`。
  8. **v3.7 实测 4 项缺陷修复与交互目录书体验大升级 (`ingest/media.py`, `analyze/keyframes.py`, `analyze/__init__.py`, `cli.py`, `render/templates/{base.html,style.css,js/notes.js,js/player.js,js/views.js}`, `tests/unit/test_hardening_v37_upgrade.py`)**：
     - 修复双轨中英字幕配对时单轨偶发中英混排导致正文被覆盖丢弃（`_flatten_monolingual_track`）；修复 `cli._probe_tool` 未激活 `.venv` 时误报 `yt-dlp: MISSING`（回退探测 `sys.executable` 同目录）；优化抽帧阈值 (`0.22`)、同章 1.8s 频闪防抖与逐章缺帧内点/中点补帧，确保长视频各章关键帧分布均衡；同步上调 `TEMPLATE_OVERHEAD_ESTIMATE = 75_000`。
     - 红区受控更新 (`render/templates/style.css`)：升级桌面 `>= 1120px` Studio 三栏分屏（左侧章节目录 + 中栏吸顶媒体剧场与本章关键帧预览条 + 右栏满高双语阅读区）、暗夜影院/纸感阅读双主题（含 `color-scheme`）、图文书摘模式（章节封面图 + 卡片排版）、逐句文本批注与 Markdown 一键复制；修复 `views.js` 跨章节字幕边界导致高亮弹回上一章及剧照墙在视口外展开问题，所有回归与 E2E 落位 `tests/unit/test_hardening_v37_upgrade.py`。

  9. **M2 v0.2 网页视频/播客扩展、三态播放降级与桌面化评估 (`sources/ytdlp.py`, `sources/rss.py`, `sources/__init__.py`, `pipeline.py`, `cli.py`, `render/templates/js/player.js`, `tests/unit/test_m2_sources.py`, `tests/unit/test_m2_player_tristate.py`, `docs/DESKTOP_PACKAGING.md`, `docs/TASKS.md`)**：
     - **Task 2.1 (`sources/ytdlp.py`)**：严格 `http://`/`https://` 公网域名校验（拦截 `file://`、`javascript:`、私网/回环/数字混淆 IP/IPv6 Zone-ID 抛 `InputError`）；安全 `subprocess.run`（列表参数、`timeout=120`、`encoding="utf-8"`、`errors="replace"`、零 `shell=True`）与 `.venv` 同目录 `yt-dlp` 解析；默认零下载（`--dump-single-json --skip-download`，采用人工字幕优先 + 有界语言变体扩展 + 无人工字幕时按需单轨自动字幕回退并容错 YouTube HTTP 429）与 `--download` 全离线归档（计算 FNV-1a 指纹并透传 `media_path` 驱动关键帧抽取）；3Blue1Brown 真实 YouTube 联调直出双语目录书通过 `clip-atlas audit`（102,113 B、11 章、117 句）。
     - **Task 2.2 (`sources/rss.py`)**：Podcasting 2.0 RSS 适配器，对 Feed/重定向目标（`_SafeRedirectHandler`）/Chapters/Transcript 实施全链路 `http(s)` 白名单与 10MB（`10_485_760` B）`Content-Length` + 分块流式防 OOM 上限，支持 `episode_index`、`<podcast:chapters>` 与 SRT/VTT/JSON `<podcast:transcript>` 自动转 VTT。
     - **Task 2.3 (`js/player.js` + `pipeline.py` + `cli.py`)**：导出 `CA.player.buildEmbedUrl`（YouTube `youtube-nocookie.com/embed` + Bilibili `player.bilibili.com/player.html`），实现三态智能播放降级（本地媒体优先 → 仅 `http(s)` 创建安全沙箱 `<iframe>` 且导出自动剥离 → `file://` 或不支持域名零 `<iframe>` 外链跳转）；`pipeline.py` 与 `cli.py`（118L）扩展 URL 自动路由与 `--rss`/`--download`/`--episode`。
     - **桌面化评估与红区 ADR**：新增 `docs/DESKTOP_PACKAGING.md`（基于仓库依赖实测：`imagehash` 牵连 116.05 MB `scipy`/`numpy`/`pywt`，静态 GPL FFmpeg 276.11 MB，提出纯 Pillow 8×8 DCT + LGPL FFmpeg + 外置热更新 `yt-dlp` 路线将 Windows 安装包压至 45–65 MB）；红区受控更新 `docs/TASKS.md` 将 M2 Task 2.1–2.3 勾选为 `✅ 已完成`。

  10. **安全审查 7 条阻断修复与自审残余加固（2026-12-19/23，红区受控更新 `vps/run-nightly.sh`, `scripts/guard_checks/{__init__,git_ops,frontend,js_lexer,py_imports,py_safety}.py`）**：夜间全量哈希 `.venv` + `.git/info` 及递归 `.nightly_runtime`，S1/S2 篡改即隔离 `.venv` 并拒跑 guard；`validate_http_url` 增加 DNS 解析校验（非 global 地址 fail-closed）与 yt-dlp `--max-filesize 2G`/字幕 10MB 上限；守卫 diff 全量 `--no-renames --no-ext-diff --no-textconv --text`，任意层级 `.gitattributes`/`.gitignore`/`.gitmodules`/`conftest.py`/`sitecustomize.py`/`usercustomize.py` 列红区；前端守卫补 `innerHTML +=`/转义属性名/别名/拼接下标/fetch/`<style>` 外链与 HTML 解析器属性检查，js_lexer 宁少抹不多抹；`subprocess.run` 禁 `**` 展开且 timeout 须正数，`from clip_atlas import <layer>` 纳入分层检查；`DIFF_ANTI_CHEAT` 补 `pytest.skip()` 且忽略引号字面量避免误伤单测样本。

  11. **白天全仓审计：M2 时长溢出、yt-dlp id 路径穿越、工具解析回退与时长上限 SSOT（2026-12-24，红区受控更新 `src/clip_atlas/schema.py`）**：`seconds_to_ms` 对 `1e308` 等有限超大秒值二次 `isfinite` 并按上限丢弃，RSS `itunes:duration` 终值超限归零；`_safe_video_id` 拒绝 `/` `\\` NUL `.` `..`；`resolve_ffmpeg` / `_resolve_binary` 在 PATH 未命中时回退 `sys.executable` 同目录，与 `doctor`/`yt-dlp` 对齐；红区 ADR：将 `MAX_DURATION_MS = 3_600_000_000` 归口 `schema.py`，`ingest/media.py`、`sources/ytdlp.py`、`sources/rss.py` 统一引用，防止 M2 再次漏同步 ingest 已有上限。回归测试落位 `tests/unit/test_audit_20261224.py`，台账 D-032/D-033/D-034。

## 下一轮夜间审计焦点（供 VPS Hermes DeepSeek + GLM 参考）
1. 保持黄区修改严格 ≤ 150 行、严禁触碰红区与白名单外文件、新增任何分支必须同步保持 **100.00% 语句与分支覆盖率**。
2. 优先围绕 M2 新增边界做纯离线对抗压测：URL 混淆/重定向绕过、DNS TOCTOU 残余、`yt-dlp` 异常章节与自动字幕 429 降级、畸形 Podcasting 2.0 JSON/RSS、三态播放器状态切换与导出剥离，新增测试写入独立 `tests/unit/test_nightly_YYYYMMDD.py`（严禁触发真实外网请求）。
3. 下一阶段 M3（图文杂志视图强化、金句分享图、剪辑 EDL/CSV 与多集合集索引）及桌面安装包 MVP 由白天 Antigravity 在 `dev` 立项推进；开工前先把本审计 PR 合入 `dev`，并确认 `docs/HANDOFF.md` 的 `--verify-proof` 为 `[PASS]`。

## 机械验证凭证
GUARD_PROOF: sha=dc9c506 | code_tree=8cace6eef585ceff | dirty=0 | mode=dev | utc=2026-12-24T05:40:00Z | tests=142 | branch_cov=100% | sig=8b228a774f5f2816
