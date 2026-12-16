# clip-atlas — 离线优先音视频“交互目录书”生成引擎 (v3.6 Hardened)

> 输入本地音视频 + 字幕（或网页视频 / 播客 RSS），输出**零外部依赖、双击即开、毫秒级中英全文检索、点击跳转回看、零 XSS** 的单文件 HTML 交互目录书。
> 同时内置 **日间 Antigravity (Gemini 4 Neon) × 夜间 VPS Hermes (DeepSeek + GLM)** 昼夜双 Agent 协同与机械防偷懒门禁体系。

## 核心特性

- **四层绝对隔离管道**：`sources/` → `ingest/` → `analyze/` → `render/`，跨层 100% 通过冻结的 Pydantic `schema.py` 契约通信（`scripts/guard.py` 通过 AST 拦截静态与动态跨层导入）。
- **脏字幕强力清洗**：`charset-normalizer` 自动探测 GBK/UTF-8/Shift-JIS，`pysubs2` 剥离 ASS/HTML/`<c>` 词级标签，内置 YouTube VTT 双行滚动字幕去重、时间轴单调归一化与双语上下行拆分。
- **离线章节与动态体积预算**：L0 容器章节优先 + L1 停顿/场景/TextTiling 纯 Python 切分；FFmpeg 9.0+ 兼容 `-fps_mode vfr` 抽帧 + 静态视频均匀补帧兜底 + pHash 去重 + **动态剩余体积预算分配器**确保单文件 HTML 严格 ≤ 2.5 MB。
- **零 XSS 与 `file://` 原生韧性**：纯 DOM API（零 `innerHTML`）、JSON 字符转义、BigInt 64-bit FNV-1a 跨语言一致文件指纹、120ms 防抖 CJK Bigram 搜索、`localStorage` 异常安全降级与三态播放支持。
- **v3.6 零信任机械执法与昼夜接力**：
  - `scripts/guard.py` + `scripts/guard_checks/`（单模块 ≤ 260 行）：零死锁 `code_tree` 签名凭证 (`--verify-proof` 含实时脏工作区拦截)、全仓 `mypy --strict`（覆盖 `src/` + `tests/` + `scripts/`）、层门面导入与别名防绕过 AST 强约束、`subprocess.run` 参数安全强校验、嵌套模板保真 JS 词法安全扫描 + Browser/Node 同构 IIFE + 60 行函数上限、Shell CRLF/`bash -n` 校验、**100% 语句与分支覆盖硬红线**、夜间严格白名单 + 反零产出机械拦截与前置 3 轮硬熔断（退出码 `5`）；
  - `vps/run-nightly.sh`：Linux VPS Hermes 物理零信任双会话编排（`env -u` 物理剥离 `GH_TOKEN` 与跨会话密钥 + 外置熔断状态 + `git rm` 全量回滚 + Session 2 只读证明锁定与 `git show-ref`/`--cached` 监控 + `EXIT trap` 强自愈回滚 + Draft PR + 晨报推送，原生兼容 Z.AI 与智谱 BigModel）。

## 快速开始

```bash
# 1. 创建虚拟环境并安装开发依赖
python -m venv .venv
# Windows: .venv\Scripts\pip install -e ".[web,dev]"
# Linux/macOS: .venv/bin/pip install -e ".[web,dev]"

# 2. 运行环境自检
clip-atlas doctor

# 3. 生成离线交互目录书
clip-atlas build ./video.mp4 -s ./video.srt -o ./index.html

# 4. 运行机械门禁（Ruff + Mypy strict + Pytest 分支覆盖率 + AST/JS/反作弊）
python scripts/guard.py --mode dev
```

## 文档索引

- [AGENTS.md](AGENTS.md) — 双 Agent 昼夜协同宪法与三色防区（v3.6）
- [docs/SPEC.md](docs/SPEC.md) — 技术规格与冻结数据契约（v3.2 冻结契约）
- [docs/TASKS.md](docs/TASKS.md) — M1/M2/M3 垂直切片任务清单
- [docs/GUARD_AND_SETUP.md](docs/GUARD_AND_SETUP.md) — v2.3→v3.6 硬化升级表与 VPS 部署指南
- [docs/HANDOFF.md](docs/HANDOFF.md) — 昼夜交接单
- [docs/DEFECT_LEDGER.md](docs/DEFECT_LEDGER.md) — 安灯缺陷台账
