# SPEC.md — clip-atlas 技术规格与冻结数据契约（v3.2 生产硬化版）

**定位**：离线优先的音视频“交互目录书”生成引擎。输入本地音视频 + 字幕（或网页视频 URL / 播客 RSS），输出**零外部依赖、双击即开、毫秒级全文检索、点击跳转回看**的单文件 HTML。
**状态**：冻结契约（【红区】文件；v3.2 在 v3.0/v3.1 基础上进一步补齐空章节悬挂子项拦截、章节与关键帧时间单调序、单次 FFmpeg 抽帧与 L1 场景切分直连、HTML 转义精确剩余体积预算、双字幕轨自动双语合并、滚动字幕时间间隔保护及全模块 Browser/Node 同构导出）。

---

## 1. 四层绝对隔离的单向落盘管道

```text
[sources/] ──▶ source.json (MediaBundle)
     │
     ▼
[ingest/]  ──▶ parsed.json (ParsedMedia)
     │
     ▼
[analyze/] ──▶ atlas.json  (AtlasDocument)
     │
     ▼
[render/]  ──▶ index.html  (单文件 HTML + audit 质量门禁)
```

- 四层包严禁静态或动态（`importlib.import_module` / `__import__`）互相导入，仅由 `pipeline.py` 串联，跨层 100% 使用 `src/clip_atlas/schema.py` 的 Pydantic 模型。
- **隐私脱敏边界**：`MediaBundle.media_path` 仅限阶段 1–3 本地使用；`AtlasDocument.media_filename` 强制纯文件名（正则 `^[^/\\]+$`），严禁将任何本机绝对路径写入 `atlas.json` 或 `index.html`。

---

## 2. 冻结数据契约（`src/clip_atlas/schema.py`，schema_version = `"1.1"`）

完整实现已落盘于 [src/clip_atlas/schema.py](../src/clip_atlas/schema.py)，核心升级：

1. **全量唯一性与引用完整性（v3.0 补齐）**：
   - `ParsedMedia` 强制 `Cue` 时间单调递增与 `Cue.id` 唯一；
   - `AtlasDocument` 强制 `Chapter.id`、`Cue.id`、`Keyframe.id` 全部唯一，同时校验 `Chapter.keyframe_id`、`Chapter.cue_ids`、`Cue.chapter_id`、`Keyframe.chapter_id` 引用完整、`Chapter`/`Cue`/`Keyframe` 时间轴单调递增，以及 `Chapter.cue_ids` 与 `Cue.chapter_id` 归属一致（且不跨章重复引用）；`schema.py` 统一导出 `MAX_DURATION_MS` 与 `MAX_SUBTITLE_BYTES`。
2. **抗漂移 `compute_doc_id`（v3.0 升级）**：
   - 存在本地媒体指纹 `fingerprint_hex` 时，仅锚定 `fp:{source_kind}:{duration_ms}:{fingerprint_hex}`，确保后续优化字幕清洗规则不会导致用户 `localStorage` 批注失效；
   - 无本地指纹（网页零下载/纯字幕）时回退至 `meta:{source_kind}:{duration_ms}:{source_url}:{normalized_first_3_cues}`。

---

## 3. 跨语言 64-bit FNV-1a 字节协议（冻结）

1. **切片规则**：`file_size <= 524288` 读全量 `[0, file_size)`；`file_size > 524288` 读头部 `[0, 262144)` 拼接尾部 `[file_size - 262144, file_size)`。
2. **尺寸编码**：末尾追加 ASCII 字节 `f":{file_size}".encode("ascii")`。
3. **哈希参数**：`offset = 0xcbf29ce484222325`、`prime = 0x100000001b3`、`mask = 0xffffffffffffffff`，每字节 `h = ((h ^ byte) * prime) & mask`，输出 16 位小写十六进制（左侧补 `0`）。
4. **JS 端强制**：必须使用 `BigInt`，由 `tests/unit/test_fingerprint_cross_lang.py` 调 `node` 实测空文件、`<=512KB`、`524288`/`524289`、`>512KB` 黄金向量 100% 一致。

---

## 4. 核心技术方案与确定性约束

### 4.1 统一异常、退出码与跨平台安全边界（`errors.py` / `fs_safety.py` / `toolpath.py` / `sources/url_guard.py`）
- `0` 成功 / `1` `ClipAtlasError`（通用兜底） / `2` `InputError` / `3` `ExternalToolError` / `4` `AuditError` / `5` `guard.py` 夜间熔断退出码。
- 所有外部 CLI 调用统一 `subprocess.run([...], encoding="utf-8", errors="replace", timeout=...)`（`ffprobe` 30s、`yt-dlp` 120s、`ffmpeg` 300s），通过 `toolpath.resolve_safe_binary` 与 `NoDefaultCurrentDirectoryInExePath=1` 阻止 Windows CWD 二进制劫持；写出 HTML/JSON/VTT 一律 `newline="\n"`（纯 LF），前置拦截 Windows 保留设备名（`CON`/`PRN`/`AUX`/`NUL`/`COM1-9`/`LPT1-9`）、非 `http(s)://` URI 方案与意外 `OSError`（转优雅退出码 `2`）。
- 远程 URL 校验（`sources/url_guard.py`）坚持 DNS fail-closed，并全量拦截 IPv4/IPv6 非公网地址（含 NAT64 `64:ff9b::/96` & `64:ff9b:1::/48`、IPv4-compatible `::/96`、SIIT `::ffff:0:0:0/96`、IPv4-mapped 私网、discard `100::/64`、doc `2001:db8::/32`、site-local `fec0::/10` 及 IPv4/IPv6 组播）。

### 4.2 脏字幕清洗与 YouTube VTT 滚动去重（`ingest/subtitles.py`）
- `charset-normalizer` 自动探测 UTF-8/BOM/GBK/GB18030/Shift-JIS；
- `pysubs2` 解析并剥离 `{...}` 样式标签、HTML 标签与 VTT `<c>` 词级时间戳；
- 滚动字幕去重（剥离连续 cue 首尾重叠行、合并同文相邻片段延展 `end_ms`）；
- `(start_ms, end_ms)` 稳定排序、修正倒挂时间轴、拆分双语 `text_primary` / `text_secondary`。

### 4.3 三级渐进式离线章节切分（`analyze/segmenter.py`）
- **L0**：容器/网页自带 `embedded_chapters` 优先继承；
- **L1（默认）**：字幕长停顿（`> 2500ms`）+ `ffmpeg` 场景变化时间戳 + 纯 Python 滑窗 TF-IDF / TextTiling 拐点；
- **L2**：预留 `--llm ollama:<model>` 可选增强（默认关闭）。

### 4.4 关键帧抽帧与动态剩余体积预算分配器（v3.0+ 硬化）
- 纯音频跳过抽帧；场景抽帧使用 `-nostdin -hide_banner -nostats -vf "select='gt(scene,0.22)',showinfo,scale='min(480,iw)':-2" -fps_mode vfr`（仅 FFmpeg < 5.1 回退 `-vsync vfr`，绝不加 `-loglevel error` 以保留 `showinfo` 时间戳）；静态/缺帧章节按 `_chapter_anchor_timestamps` 补帧（跨度 `< 20s` 取首帧，`20–30s` 取内点 `+4s`，`>= 30s` 取内点 + 中点）；`imagehash.phash`（汉明距离 `<= 6`）去重且二轮去重强制保留每章至少一张首锚帧。
- **动态剩余体积预算分配器（解决长播客/长字幕爆 2.5MB 隐患）**：
  - 单文件 HTML 总上限 **2,500,000 bytes**；
  - 先计算文本、字幕 JSON、CSS/JS 模板固定开销 `overhead_bytes`，动态得出帧预算：
    `frame_base64_budget = max(0, 2_500_000 - overhead_bytes - 100_000)`（安全冗余 100KB，且上限不超过 1.8MB）；
  - 超预算时确定性收敛：每章节首帧保底 → 剩余按场景分降序（上限 120 帧）→ 降档重编码 `480px/q=62` → `480px/q=48` → `360px/q=42` → `240px/q=35` → 按需均匀抽稀至严格 ≤ `frame_base64_budget`。

### 4.5 前端单文件零 XSS、`file://` 韧性与长视频性能（v3.0 升级）
- `base.html`（≤150 行）+ `style.css` + 5 个微模块（`fingerprint` → `search` → `player` → `notes` → `views`，各 ≤250 行），纯 DOM API（`createElement` + `textContent`），全仓零 `innerHTML`/`insertAdjacentHTML`/`eval`/`new Function`/`javascript:` URI。
- `builder.py` 序列化 JSON 时转义 `<`/`>`/`&` 为 `\u003c`/`\u003e`/`\u0026` 及 U+2028/U+2029。
- `localStorage` 使用命名空间 `clip_atlas::${doc_id}::notes` + `try/catch` 内存 `Map` 降级；读取 `atlas-user-notes` 时做类型与大小边界校验（防止导入畸形批注 HTML 崩溃）。
- `search.js`：英文词边界 + CJK Bigram + 单字兜底，新增 **120ms 输入防抖与单屏最大渲染上限（+“加载更多”）**，确保 4 小时 3000+ 条字幕零卡顿。
- 媒体挂载降级链：拖拽/单文件 `<input type="file">` 优先 → `webkitdirectory` 批量 FNV-1a 匹配 → 仅在 `window.isSecureContext && "showDirectoryPicker" in window` 启用目录选择器；三态智能播放（本地媒体 / `http(s)` Embed / `file://` 封面 + `?t=` 外链）。

---

## 5. 产物质量门禁（`clip-atlas audit`，不通过抛 `AuditError` 退出码 `4`）

1. **文件体积与字节一致**：单文件 HTML 总大小 **≤ 2,500,000 bytes**；`render_html` 以 LF 落盘，CLI `audit` 先验 `stat().st_size` 再按原始字节解码 UTF-8，与 `audit_html` 字节口径完全一致。
2. **结构完整与零 XSS**：合法 `<!DOCTYPE html>`、可解析的 `atlas-data` / `atlas-user-notes` JSON、离线校验 `source_url` 仅限 `http(s)://`、严格 `<script>`/`<style>` 标签栈，并在 HTML 实体解码后拦截 `on*`、`srcdoc`、`ping` 与 `href`/`src`/`action`/`data`/`xlink:href`/`formaction`/`poster`/`cite`/`background`/`manifest`/`srcset` 中的活跃脚本/危险 `data:` URI（`srcset` 对合法 WebP base64 中的 `//` 零误报）。
3. **章节有效性**：非空字幕时章节数 ≥ 1，且有效命名章节占比 ≥ 50%。
4. **单文件零外链**：HTML 解析器拦截外部 `<script src>`、`<link href>`、`<base href>`、媒体/表单/对象外链、`<meta http-equiv="refresh">` 与 `srcset`/`poster` 外链；剥离惰性 `atlas-data` 与 `atlas-user-notes` JSON 及 WebP blob 后再拦截 CSS `@import` / `url()` 外链。
5. **零本机路径泄露（覆盖全页含 `atlas-data` 及 JSON 转义）**：剥离 WebP base64 blob 后全页扫描并拦截原始及 JSON 转义 Windows 盘符（`C:\`、`C:/`、`C:\\`）、Windows UNC（`\\server\share`）、POSIX UNC（`//server/share`）、POSIX 本机路径（`/Users/`、`/home/`、`/tmp/`、`/etc/`、`/Volumes/` 等）与全部 `file://` 形态（`file:///`、`file://C:/`、`file://localhost/`、`file://server/share/`）。
