# GUARD_AND_SETUP.md — clip-atlas v3.2 升级说明与初始化运维指南

本仓库已落盘 v3.2 生产硬化版的全部红区配置、机械执法脚本与 VPS Hermes 双会话编排。

## 1. 从 v2.3 → v3.0 → v3.2 的核心硬化升级

| 维度 | v2.3 原版隐患 | v3.0 生产硬化解法 |
| :--- | :--- | :--- |
| **凭证防死锁与防伪** | 提交 `HANDOFF.md`/`NIGHTLY_REPORT.md` 会改变 `HEAD` SHA 导致凭证永远对不上 | 绑定 `code_tree`（仅哈希 `src/`、`tests/`、`pyproject.toml`、`guard.py`）+ `sig` 签名 + `--verify-proof` 机检验真 |
| **跨层导入 AST** | 仅检 `import`/`from`，漏掉 `importlib.import_module` / `__import__` | 补齐动态导入调用节点 AST 拦截 |
| **吞异常 AST** | 仅检单语句 `except Exception:`，多行或 `except (Exception, ValueError):` 可绕过 | 升级为元组类型 + 全惰性语句块检测，且覆盖 `src/` + `tests/` |
| **测试防偷懒** | 未拦截 Diff 中净减少 `assert` 数量或测试内 `assert not False` | 新增 Diff `assert` 净减少拦截 + `tests/` 全量 AST 扫描 |
| **JS XSS 扫描** | 漏掉 `insertAdjacentHTML`/`createContextualFragment`/`new Function`/`setAttribute("on...")`/`javascript:` | 补齐 6 类高危 DOM/执行面拦截 + 正则字面量安全剥离 |
| **3 轮熔断** | 仅打印提示文字，不阻止 AI 继续跑第 4 轮且依赖 AI 自觉回滚 | `guard.py` 启动即前置检查，达 3 轮直接以退出码 `5` 硬拒；`vps/run-nightly.sh` 外层强制回滚 `src/` |
| **CI 执法分流** | CI 固定跑 `--mode dev`，夜间 PR 越权不会在云端被拦 | `.github/workflows/ci.yml` 自动识别 `nightly/*` 分支并跑 `--mode ci-nightly --verify-proof` |
| **VPS 双会话真隔离** | 仅 4 行 venv 命令，缺 Hermes 编排与防合谋硬隔离 | 交付完整 `vps/setup-vps.sh` + 双 Hermes Profile + `run-nightly.sh`（校验 GLM 零改码）+ Draft PR + 晨报推送 |
| **Schema 契约** | `AtlasDocument` 漏检 `Keyframe.chapter_id` 与重复 ID；`compute_doc_id` 易随字幕重洗漂移 | `schema.py` v1.1 补齐唯一性/全引用校验与本地指纹优先 `doc_id` |
| **体积预算与审计** | 静态 1.8MB 帧预算遇长字幕会破 2.5MB；`audit` 易漏 JSON 双反斜杠路径 | 动态剩余预算 `max(0, 2.5MB - overhead - 100KB)` + 骨架转义精确计量 + 全盘符/POSIX 路径泄露扫描 |
| **v3.2 防屎山全仓一致性** | `mypy` 仅扫 `src/`；无门面导入/函数长度/Shell LF/JS 同构约束；VPS `git push` 未绑定 `GH_TOKEN` | 全仓 `mypy --strict`（含 `tests/` 与 `guard.py`）、93% 分支覆盖硬红线、门面与顶层导入 AST 强拦、`subprocess.run` 强校验、确定性 JS 词法器 + 同构 IIFE、Shell CRLF/`bash -n` 校验、VPS `gh auth setup-git` + `EXIT trap` 自愈与 GLM 全仓零信任快照 |

## 2. 本地 Windows（Antigravity + Neon）初始化

```powershell
cd C:\Users\123\.gemini\antigravity\scratch\clip-atlas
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
