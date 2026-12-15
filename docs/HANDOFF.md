# HANDOFF.md — clip-atlas 昼夜交接单（v3.0）

- **日期**：2026-12-15
- **当前里程碑**：M1（纯离线铁血闭环 v0.1 MVP — 全部完成 ✅）
- **今日完成任务**：Task 1.1 ~ Task 1.5（全链路离线管道、零 XSS 单文件前端、Playwright `file:///` E2E、v3.0 机械执法门禁与 VPS Hermes 双会话编排）
- **今日改动文件**：
  - `src/clip_atlas/{__init__,errors,schema,pipeline,cli}.py`
  - `src/clip_atlas/sources/local.py`（64-bit FNV-1a 跨语言指纹 + 音视频/字幕自动配对）
  - `src/clip_atlas/ingest/{subtitles,media}.py`（GBK 自动探测 + YouTube VTT `<c>` 预剥离与滚动去重 + `ffprobe` 探测）
  - `src/clip_atlas/analyze/{segmenter,keyframes,__init__}.py`（L0/L1 纯 Python 切分 + FFmpeg 9.0+ `-fps_mode vfr` + 静态补帧 + pHash 去重 + 动态剩余体积预算分配器）
  - `src/clip_atlas/render/{builder.py,templates/base.html,templates/style.css,templates/js/*.js}`（纯 DOM API 零 XSS + BigInt FNV-1a + 120ms 防抖 CJK Bigram 搜索 + `localStorage` 异常降级 + `audit`）
  - `scripts/guard.py`、`vps/*`、`skills/*`、`.github/workflows/ci.yml`、`tests/{unit,e2e,fixtures}/*`
- **红区变更 ADR**：v2.3 -> v3.0 生产硬化升级（`code_tree` 零死锁签名凭证、动态导入/多行吞异常/断言削弱全 AST 拦截、前置 3 轮硬熔断、CI 夜间分流、Schema 唯一性与 `Keyframe.chapter_id` 引用校验、动态剩余体积预算、VPS 物理双会话编排）；`.gitignore` 忽略由 `tests/conftest.py` 确定性生成的二进制/GBK 夹具以保证纯文本仓库与 CI 零脏区。
- **白天 `GUARD_PROOF`（须经 `python scripts/guard.py --verify-proof docs/HANDOFF.md` 验真）**：
  `GUARD_PROOF: sha=f691faf | code_tree=975542f262a03e1b | dirty=0 | mode=dev | utc=2026-12-15T12:15:26Z | tests=27 | branch_cov=89% | sig=024b6a24b744e33b`
- **Pending / 已知未完事项（夜间禁止越权补写功能）**：
  - M2（`sources/ytdlp.py`、`sources/rss.py`、Embed 播放器）与 M3（Book View / 批注导出 / EDL）留待下一阶段由白天 Neon 推进。
- **今晚重点审查项（DeepSeek 排雷 + GLM 只读终审）**：
  1. 针对 `analyze/segmenter.py`（当前分支覆盖 61%）与 `ingest/media.py`（67%）补充真实边界单测（例如极端短片段合并、TextTiling 余弦拐点、含容器内嵌章节的 `ffprobe` JSON 解析）；
  2. 核查 `ingest/subtitles.py` 在多层 VTT 滚动重叠与畸形时间戳下的边界健壮性；
  3. 验证 `render/templates/js/player.js` 与 `views.js` 在极端超长字幕（> 500 条）分片加载下的表现。
