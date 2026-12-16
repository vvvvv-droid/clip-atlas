# DEFECT_LEDGER.md — clip-atlas 安灯缺陷台账

> 精益铁律：**绝不修同一个 AI 犯的错两次**。每次夜间捕到共性 Bug 或复盘发现 AI 偷懒/漏检，登记于此并转化为永久门禁（`scripts/guard.py`）或回归测试（`tests/`）。

| ID | 日期 | 发现阶段 | 缺陷 / 偷懒现象 | 根因分类 | 永久机械对策 | 状态 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| D-001 | 2026-12-15 | v2.3 红队审计 | 提交 `HANDOFF.md`/`NIGHTLY_REPORT.md` 改变 `HEAD` 导致 `GUARD_PROOF` SHA 死锁 | 凭证锚点错误 | 升级为 `code_tree`（仅哈希代码/测试/依赖/门禁）+ `sig` + `--verify-proof` | Active |
| D-002 | 2026-12-15 | v2.3 红队审计 | `guard.py` 未拦截 `importlib.import_module` 跨层调用与多行/元组 `except Exception:` 吞异常 | AST 规则缺口 | `guard.py` v3.0 补齐动态导入与全量惰性语句块 AST 拦截（覆盖 `src/`+`tests/`） | Active |
| D-003 | 2026-12-15 | v2.3 红队审计 | CI 仅跑 `--mode dev`，未对 `nightly/*` 强制执行夜间红黄区门禁 | CI 分流缺失 | `ci.yml` 按分支自动分流至 `guard.py --mode ci-nightly --verify-proof` | Active |
| D-004 | 2026-12-15 | v2.3 红队审计 | `AtlasDocument` 漏检 `Keyframe.chapter_id` 及重复 ID；`compute_doc_id` 易因字幕重洗漂移 | 契约不变量缺口 | `schema.py` v1.1 补齐唯一性/引用完整性与指纹优先 `doc_id` | Active |
| D-005 | 2026-12-15 | v2.3 红队审计 | 固定 1.8MB 帧预算在长字幕场景下会顶破 2.5MB 总 HTML 上限 | 预算公式静态化 | 升级为动态剩余预算 `max(0, 2.5MB - overhead - 100KB)` | Active |
| D-006 | 2026-12-15 | v3.1 多轮红队审计 | `mypy 2.x` 与 Pydantic `BaseModel` `@dataclass_transform` 冲突导致 `schema.py` 报 8 个 `explicit-any` 阻塞门禁 | 工具链版本漂移 | `pyproject.toml` 仅对 `clip_atlas.schema` 放开 mypy `explicit-any`，同时在 `guard.py` 用 AST 全仓死禁 `typing.Any`/`*.Any` | Active |
| D-007 | 2026-12-15 | v3.1 多轮红队审计 | `guard.py` 仅扫描 git diff 导致已合入的 `# noqa`/`# type: ignore`/`pytest.mark.skip`、无断言测试、`contextlib.suppress(Exception)`、`except Exception: return []`、超长函数、孤儿 JS/悬空 DOM ID 及 `mode=dev` 凭证冒充 `ci-nightly` 可绕过 | 门禁覆盖缺口 | `guard.py` v3.1 升级全仓 AST+正则扫描、60 行函数上限、`schema/errors` 核心隔离、层 `__init__.__all__`、DOM ID 与 JS 双向核验、`expected_modes` 凭证绑定，并写入 `test_hardening_v31.py` | Active |
| D-008 | 2026-12-15 | v3.1 多轮红队审计 | `sources/local.py` 同目录字幕匹配用 `startswith(stem)` 导致 `lecture1.mp4` 误吸 `lecture10.srt` | 前缀碰撞 Bug | 改为精确 stem 或 `.`/`_`/`-` 分隔符匹配，补充永久回归测试 | Active |
| D-009 | 2026-12-15 | v3.1 多轮红队审计 | `ingest/subtitles.py` 漏解 `<MM:SS.mmm>` VTT 时间戳、多层滚动字幕重复、CJK 合并插空格、重叠字幕 `duration_ms`/`end_ms` 截断 | 字幕与时长边界 Bug | 升级多行后缀前缀重叠去重、短 VTT 正则、CJK 无空格拼接、`max(end_ms)` 计算 | Active |
| D-010 | 2026-12-15 | v3.1 多轮红队审计 | `analyze/segmenter.py` 未排序内嵌章节且归属条件冗余；`keyframes.py` 负 `pts_time` 致帧错位、>120 章超上限、超短视频重复补帧 | 分析层边界 Bug | 内嵌章节先按 `(start_ms, end_ms)` 排序再精确区间匹配；负 PTS 归零、强制截断 `MAX_KEYFRAMES`、补帧时间戳去重 | Active |
| D-011 | 2026-12-15 | v3.1 多轮红队审计 | `render/builder.py` 外链正则可被属性倒序/协议相对 `//`/无引号 `src`/CSS `url()` 绕过且 `</script` 检出为死代码 | 离线审计绕过 | 加固全量外链正则与唯一 `atlas-data` 块 + 禁止未转义 `<` 校验 | Active |
| D-012 | 2026-12-15 | v3.1 多轮红队审计 | 前端 `player.js` 挂载删除 `#player-status`、外链 URL 破坏 `#hash`、快捷键拦截 `Ctrl+K/L` 与 `NaN` 时长归零；`views.js` 仅高亮首词且点章节不滚动；`vps/run-nightly.sh` 宽松 `VERDICT` 匹配与隔离监控漏红区 | 前后端交互与调度脚本缺陷 | 全量修复并沉淀 Node 行为回归测试与 `bash -n`/`sh -n` 校验 | Active |
| D-013 | 2026-12-16 | v3.2 深度审计 | `guard.py` 未扫 `tests/` 与自身 `mypy --strict`，漏拦编排层绕过 `__all__`、函数内懒加载 `import`、无 `timeout`/`encoding` 的 `subprocess.run`、无 `new` 的 JS `Function()`、多行除法 `/` 词法误判、非同构 `notes.js`、`.sh` CRLF 及 `--verify-proof` 未检磁盘脏工作区 | 门禁防屎山缺口 | `guard.py` v3.2 升级全仓 `mypy --strict`、门面导入与顶层导入 AST 强拦、确定性 JS 词法器、60 行 JS 函数上限、Shell CRLF/`bash -n` 校验与实时脏工作区验真（覆盖率红线提至 93%） | Active |
| D-014 | 2026-12-16 | v3.2 深度审计 | `AtlasDocument` 在 `chapters=[]` 时放行悬挂 `Cue`/`Keyframe` 且未校验章节/关键帧单调序 | 契约不变量缺口 | `schema.py` 补齐空章节非空子项拦截与 `chapters`/`keyframes` 时间轴单调递增校验 | Active |
| D-015 | 2026-12-16 | v3.2 深度审计 | `subtitles.py` 未解码 HTML 实体（`&amp;`/`&nbsp;`）、精简 `.ass` 探测失败、滚动去重未限时间间隔致远距重复台词被吞并跨停顿拉长 `end_ms`；`media.py` 双字幕轨未双语配对 | 字幕与双轨摄入缺陷 | 新增 UTF-16/32 BOM 快径、扩展名格式兜底、标签剥离+实体解码、`ROLLING_MAX_GAP_MS=1500` 间隔保护及双轨时间对齐自动双语合并 | Active |
| D-016 | 2026-12-16 | v3.2 深度审计 | `analyze_media` 先切章节再抽帧导致 `scene_timestamps_ms` 断连闲置；预算估算漏算 `chapters` 与 HTML 转义膨胀；TextTiling 6 倍重分词与 1080p 反复重解码 | 分析管道断连与性能瓶颈 | 单次 FFmpeg `scale<=480` 抽帧前置喂入 `segment_chapters`、骨架 JSON 转义精确计量、`budget.py` RGB 缓存+早停+章节首帧保底抽稀、`bisect` 二分加速 | Active |
| D-017 | 2026-12-16 | v3.2 深度审计 | `notes.js` Node 加载崩溃；`search.js` 中英连写（`AI视频`）漏检且 `Set` 交集分配重；`views.js` 分页全量清空重绘 DOM（`O(N^2)`）；`cli.py audit` 超大/非 UTF-8/契约错误未优雅返回退出码 4 | 前端同构、检索精度与 CLI 健壮性 | 全模块 Browser+Node 同构 IIFE、CJK/非 CJK 边界切词+稀有词优先有序归并交集、增量 `DocumentFragment` 分页追加、`audit` 前置体积拦截与 `ValidationError->AuditError(4)` | Active |
| D-018 | 2026-12-16 | v3.2 深度审计 | `vps/setup-vps.sh` 未 `set -a` 导出环境变量且缺 `GLM_BASE_URL` 智谱 BigModel 自动切换；`run-nightly.sh` 异常/熔断退出未用 `trap` 自愈回干净 `dev`，GLM 监控用黑名单易漏根目录文件 | VPS 夜间编排可靠性缺陷 | `set -a` 全量导出 + Python 零注入生成双 Profile（原生支持 `zai` 与 `custom` BigModel）、`EXIT trap` 强自愈回干净 `dev`、GLM 全仓零信任白名单快照 | Active |
