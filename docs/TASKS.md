# TASKS.md — clip-atlas 分阶段垂直切片任务清单（v3.2 生产硬化版）

**执行原则**：按 M1 → M2 → M3 顺序推进，每次只领 1 个独立任务；每个任务必须配套单元测试，提交代码 commit 后运行 `python scripts/guard.py --mode dev`（确认 `dirty=0`），将带 `code_tree` 与 `sig` 的 `GUARD_PROOF` 写入 `docs/HANDOFF.md` 再提交，并经 `python scripts/guard.py --verify-proof docs/HANDOFF.md` 返回 `[PASS]` 后才算完成。

---

## 里程碑 M1：纯离线铁血闭环（v0.1 MVP — 已完成 ✅）

### Task 1.1：仓库基建、v3.0 机械执法门禁与 VPS 双会话编排（✅ 已完成）
- **目标**：落盘全部【红区】配置、v3.0 `guard.py`、自动分流 `ci.yml`、VPS Hermes 双 Profile 编排脚本与三角色共享 Skill。
- **验收**：`python -m unittest tests/unit/test_guard_v3.py` 100% 通过；安装 `.venv` 后 `python scripts/guard.py --mode dev` 绿灯并输出 canonical `GUARD_PROOF`。

### Task 1.2：冻结契约快照与本地输入适配（`schema.py` + `sources/local.py`）（✅ 已完成）
- **目标**：补齐 `tests/fixtures/atlas_schema.snapshot.json` 快照防回归测试，实现 `sources/local.py`（音视频/字幕自动配对 + 冻结 64-bit FNV-1a 字节指纹）。
- **验收**：覆盖 MP4+SRT、MP3+VTT、无媒体纯字幕、缺失文件抛 `InputError`、`Keyframe.chapter_id` 与 ID 唯一性校验、稳定 `compute_doc_id` 抗字幕重洗漂移、FNV-1a 黄金向量。

### Task 1.3：字幕清洗与媒体探测（`ingest/`）（✅ 已完成）
- **目标**：实现 `ingest/subtitles.py`（编码探测 + `pysubs2` + 标签剥离 + YouTube VTT 滚动去重 + 时间轴单调化 + 双语拆分）与 `ingest/media.py`（`ffprobe` 时长/fps/音视频判定/自带章节，全带 `timeout` 与 `errors="replace"`）。
- **验收**：脏 SRT/VTT 黄金夹具 100% 通过，缺失 `ffprobe` 抛 `ExternalToolError`。

### Task 1.4：离线分析引擎与动态剩余体积预算分配器（`analyze/`）（✅ 已完成）
- **目标**：实现 `analyze/segmenter.py`（L0 自带章节 + L1 停顿/场景/TextTiling）与 `analyze/keyframes.py`（`-fps_mode vfr` 场景抽帧 + 静态补帧兜底 + pHash 去重 + 动态剩余体积预算分配器）。
- **验收**：15s MP4 正确输出章节与去重 WebP 关键帧；静态视频触发补帧；超长字幕模拟触发动态预算收敛且总 HTML 严格 ≤ 2.5MB；MP3 自动跳过抽帧。

### Task 1.5：零 XSS 模块化单文件前端、管道编排与 `audit`/`doctor`（`render/` + `pipeline.py` + `cli.py`）（✅ 已完成）
- **目标**：`base.html`（≤150 行）+ `style.css` + 5 个纯 DOM API JS 模块（含 120ms 搜索防抖与 `atlas-user-notes` Schema 校验）+ `render/builder.py`（含 JSON 转义路径泄露扫描的 `audit`）+ `pipeline.py` + 极薄 `cli.py`（≤120 行含 `doctor`）。
- **验收**：`node` 实测 `fingerprint.js` 跨语言黄金向量 100% 一致；Playwright `file:///` 打开 **0 Console Error**，XSS/禁用 `localStorage`/3000+ 条字幕搜索均顺畅通过。

---

## 里程碑 M2：网页直出与播客扩展（v0.2 — 已完成 ✅）
- **Task 2.1（✅ 已完成）**：`sources/ytdlp.py`（`timeout=120`、`errors="replace"`、严格 `http(s)` 校验、默认零下载 + 智能人工优先/受控自动字幕回退 + `--download` 全离线归档，静态 fixture 100% 离线单测）
- **Task 2.2（✅ 已完成）**：`sources/rss.py`（Podcasting 2.0 Chapters/Transcript，协议白名单 + 重定向拦截 + 10MB 防 OOM 保护）
- **Task 2.3（✅ 已完成）**：`player.js` 三态智能播放降级（本地媒体 / `http(s)` Embed / `file://` 封面 + `?t=` 外链，消灭破损 `<iframe>`） + `docs/DESKTOP_PACKAGING.md` 桌面安装包可行性评估

## 里程碑 M3：出圈传播与专业剪辑闭环（v0.3）
- **Task 3.1（✅ 已完成基础版）**：图文杂志视图（Book View：`data-mode="book"` 速览 / 精听一键切换已于 v3.7 落盘，后续可继续视觉强化）
- **Task 3.2（🟡 部分完成）**：✅ 带批注另存为单文件 HTML（`Blob` 打包 `atlas-user-notes` + `exportAnnotatedHtml`） / ⬜ Canvas 金句分享图
- **Task 3.3**：剪辑师粗剪导出（EDL / CSV + `ffmpeg` 切片命令）+ 文件夹多集合集索引
