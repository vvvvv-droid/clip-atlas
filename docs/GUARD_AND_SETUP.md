# GUARD_AND_SETUP.md — clip-atlas v3.6 升级说明与初始化运维指南

本仓库已落盘 v3.6 零信任夜间边界、100% 覆盖率门禁与全量 E2E 硬化版的全部红区配置、机械执法脚本与 VPS Hermes 双会话编排。

## 1. 从 v2.3 → v3.6 的核心硬化升级

| 维度 | 早期隐患 | v3.6 生产硬化解法 |
| :--- | :--- | :--- |
| **凭证防死锁与防伪** | 提交 `HANDOFF.md`/`NIGHTLY_REPORT.md` 会改变 `HEAD` SHA 导致凭证永远对不上 | 绑定 `code_tree`（哈希 `src/`、`tests/`、`pyproject.toml`、`scripts/`）+ `sig` 签名 + `--verify-proof` 机检验真 |
| **跨层导入 AST** | 仅检 `import`/`from`，漏掉 `importlib.import_module` / `__import__` | 补齐动态导入调用节点 AST 拦截与编排层 `__all__` 门面强约束 |
| **吞异常 AST** | 仅检单语句 `except Exception:`，多行或 `except (Exception, ValueError):` 可绕过 | 升级为元组类型 + 全惰性语句块检测，且覆盖 `src/` + `tests/` + `scripts/` |
| **测试防偷懒** | 未拦截 Diff 中净减少 `assert` 数量或测试内 `assert not False` | 新增 Diff `assert` 净减少拦截 + `tests/` 全量 AST 扫描 + **100% 分支覆盖硬红线** + `ci-nightly` 强制至少新增 2 项测试 |
| **JS XSS 与契约扫描** | 漏掉模板插值 `${...}`、跨模块 `CA.<mod>.<fn>` 漂移及 6 类高危 DOM 面 | 确定性 JS 词法器（保真扫描 `${...}`）+ 跨模块导出契约核验 + 同构 IIFE 校验 |
| **3 轮熔断** | 仅打印提示文字，不阻止 AI 继续跑第 4 轮且依赖 AI 自觉回滚 | `guard.py` 启动即前置检查，达 3 轮直接以退出码 `5` 硬拒；`vps/run-nightly.sh` 外层强制回滚 `src/` |
| **CI 执法分流** | CI 固定跑 `--mode dev`，夜间 PR 越权不会在云端被拦；push 时相对 `origin/dev` diff 为空且 `--verify-proof` 未校验实际 `tests` 数 | `.github/workflows/ci.yml` 按分支自动分流至 `--mode ci-nightly` 或 `--mode ci-dev` + 注入事件感知 `GUARD_BASE_REF`（PR 用 `base.sha`、push 用 `before`），同步核验 `HANDOFF.md`/`NIGHTLY_REPORT.md` 的模式、100% 覆盖率、十六进制 `sha` 及 `recorded_tests == actual_pytest_passed` |
| **VPS 双会话真隔离** | 仅 4 行 venv 命令，缺 Hermes 编排与防合谋硬隔离 | 交付完整 `vps/setup-vps.sh` + 双 Hermes Profile + `run-nightly.sh`（全仓白名单防 GLM 越权改码）+ Draft PR + 晨报推送 |
| **Schema 契约** | `AtlasDocument` 漏检 `Keyframe.chapter_id`、重复 ID 及 cue 单调/归属一致性；`compute_doc_id` 易漂移 | `schema.py` v1.1 补齐唯一性/全引用/cue 单调与章节归属校验、SSOT 冻结常量（含 `MAX_DURATION_MS`/`MAX_SUBTITLE_BYTES`）与 `atlas_schema.snapshot.json` 契约锁 |
| **体积预算与审计** | 静态 1.8MB 帧预算遇长字幕会破 2.5MB；外链扫描误报字幕/批注 CSS；漏检 `srcset`/`ping`/`cite`/`srcdoc` 与多形态 `file://`/POSIX UNC | 动态剩余预算 `max(0, 2.5MB - overhead - 100KB)` + 仅在 CSS 外链扫描前剥离 `atlas-data`/`atlas-user-notes` + HTML 解析器全属性审计（WebP `srcset` 零误报）+ 全页全平台路径泄露扫描 |
| **v3.5 模块化门禁与性能硬化** | 单体 `guard.py` 超长、前端缺播放同步与批注导出、热路径存在 2x–18x 性能浪费 | `scripts/guard_checks/` 8 模块拆分（硬红线 ≤ 260L）+ 孤儿检测覆盖 `scripts/guard_checks/`；全仓 `mypy --strict`（`src`+`tests`+`scripts`）；前端 rAF 同步+事件委托+懒建索引+离线导出；后端原生 `int.bit_count()` pHash 去重与模板缓存 |
| **v3.6 零信任 Hermes 边界与零漏洞收口** | Hermes 子进程继承 `GH_TOKEN`/跨会话密钥、熔断文件放仓内、熔断回滚漏删新建 `src/` 文件、非红非绿根文件可绕过夜间门禁、模块别名与嵌套模板 XSS 可绕过 AST/词法器、导出 HTML 漏审 `#atlas-user-notes` 与单段 POSIX 路径泄露 | `vps/run-nightly.sh` 物理剥离 `GH_TOKEN`/跨会话密钥 + 外置 `CLIP_ATLAS_ATTEMPTS_FILE` + `git rm` 全量熔断回滚 + Session 2 `git show-ref`/`--cached`/`chmod a-w` 零信任防篡改 + `nightly/*` 严格白名单与反零产出硬拦；AST/词法器封堵模块别名、嵌套模板与方括号 XSS；`audit_html` 审计 `#atlas-user-notes`、内联 XSS 与单段路径；100% 分支覆盖率 + 全量 Playwright E2E 闭环 |

## 2. 本地 Windows（Antigravity + Neon）初始化

```powershell
cd <your-clip-atlas-repo-dir>
git init -b dev
python -m venv .venv
.\.venv\Scripts\pip install -e ".[web,dev]"
.\.venv\Scripts\playwright install chromium
Copy-Item scripts\pre-push.sh .git\hooks\pre-push
.\.venv\Scripts\python scripts\guard.py --mode dev
```

## 3. Linux VPS（Hermes + DeepSeek / GLM）一键部署

```bash
# 1. 克隆你的 GitHub 仓库到 VPS，首次运行生成 ~/.clip-atlas-nightly.env
bash vps/setup-vps.sh

# 2. 编辑 ~/.clip-atlas-nightly.env 填入 REPO_DIR / GH_TOKEN / DEEPSEEK_API_KEY / GLM_API_KEY
#    （如使用国内智谱 BigModel，设置 GLM_PROVIDER="custom" 与 GLM_BASE_URL="https://open.bigmodel.cn/api/paas/v4"）
nano ~/.clip-atlas-nightly.env

# 3. 再次执行完成依赖安装与 DeepSeek/GLM 双隔离 Profile 写入
bash vps/setup-vps.sh

# 4. 手动干跑一次验证全流程
bash vps/run-nightly.sh

# 5. 注册每晚 02:00 定时任务
bash vps/register-cron.sh
```
