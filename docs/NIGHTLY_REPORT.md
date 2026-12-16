# NIGHTLY_REPORT.md — 夜间独立审计与修复报告模板（v3.6）

- **日期 / 分支**：`nightly/YYYYMMDD`
- **终审结论（必须独占一行，填写 `VERDICT: APPROVE` 或 `VERDICT: REJECT`）**：

VERDICT: REJECT

- **机器凭证（必须由 `python scripts/guard.py --verify-proof docs/NIGHTLY_REPORT.md` 验真通过）**：
  `GUARD_PROOF: sha=... | code_tree=... | dirty=0 | mode=nightly | utc=... | tests=... | branch_cov=...% | sig=...`

## 五项强制核查清单（必须附文件路径 + 行号 + 实测输出）

1. **脏字幕输入（GBK/时间轴倒挂/VTT 滚动去重/XSS）**：...
2. **跨平台路径与 `subprocess` 安全（无 `shell=True`、`timeout`、`errors="replace"`、`-fps_mode vfr`）**：...
3. **`file://` 协议韧性（零 `crypto.subtle`、`localStorage` 降级、BigInt FNV-1a 一致性）**：...
4. **单文件动态体积预算（≤2.5MB）、JSON 转义路径零泄露与 `clip-atlas audit`**：...
5. **`schema.py` 契约完整性与 Schema 快照一致性**：...

## 新增回归测试（至少 2 个非凑数边界测试，附分支覆盖率变化）

- ...

## 熔断 / 升级留给白天 Neon 的高风险项

- 无（或详列报错栈与卡点）
