# local-publisher · v1.6.0（预检与告警版：发布前只读预检、分级告警 + 完整上线闭环）

**在线阅读**：[GitHub](https://github.com/johboby/publisher-skeleton) ｜ [Gitee](https://gitee.com/deepcy/publisher-skeleton) ｜ [GitCode](https://gitcode.com/a313136031/publisher-skeleton)
**详细文档**：[docs/index.md](docs/index.md)

![GitHub](https://img.shields.io/badge/GitHub-johboby-181717?logo=github) ![Gitee](https://img.shields.io/badge/Gitee-deepcy-C71D23?logo=gitee) ![GitCode](https://img.shields.io/badge/GitCode-a313136031-0096FF) ![License](https://img.shields.io/badge/License-MIT-green)


对应《多平台自动发布工具开发方案》M0–M5 主链路，并按《发布网关可靠性改进研究》完成 P0/P1 加固。

**定位**：本地、有审批、可恢复的**半自动发布工作台**，不是无人值守矩阵发布器。
核心不变量：队列只承诺「至少一次执行」；外部副作用靠 effect 账本与平台回查收敛，不假装恰好一次。

| 平台 | 形态 | 适配器 | 登录态 |
| --- | --- | --- | --- |
| 知乎 | 文章 | Playwright DOM + YAML 选择器 | 一账号一持久化 profile + 加密 `storage_state` |
| B站 | 视频 | biliup CLI 后端（`needs_browser=false`） | 一账号一 biliup cookie 文件 |

> **安全默认**：`publish.mode: draft`；B站投稿默认 `{"is_only_self":1}`（仅自己可见）。
> `worker --live` 或改 config 才会走公开发布路径，且需重新审批（令牌绑定发布模式）。

## 快速开始

```bash
cd publisher-skeleton
uv sync
uv run playwright install chromium     # 知乎适配器需要
# B站另需安装 biliup：npm i -g @biliup/cli 或下载 biliupR release
python -m publisher.cli init
python -m publisher.cli doctor
python -m publisher.cli bili-doctor
python -m unittest discover -s tests -v     # 314 tests（v1.5 的 284 + 预检与告警 30）
```

## v1.6.0 预检与告警版（30 个新增回归测试，314 全通过）

按推进方案 **P1 预检流水线 + P2 告警体系**落地。主题：无效任务到 worker 才炸、风控概率偏高、告警刷屏且无脱敏、配置写错静默不生效。**不新增适配器，MCP 仍 11 工具**。

| 编号 | 复现结果 | 修复 |
| --- | --- | --- |
| K-01 | 无入队前校验：缺视频文件的 B站任务、超长标题、冷却中的账号照样入队，直到 worker 才失败 | `publisher/gateway/precheck.py`：账号（enabled/冷却/间隔/日配额/profile 锁/策略）、内容（标题/正文/标签/控制字符）、媒体（存在/大小/格式白名单/封面）、平台规则（tid/版权与转载 source）、风控（近 1h 失败次数）五个维度只读预检；**规则直接读各平台 `selectors/*.yaml` 的 content_rules**，不复制常量，改 YAML 预检立刻跟着变；包内路径回退避免静默退化成宽松默认规则 |
| K-02 | `enqueue` 直接开事务消费令牌，预检无处安放 | 预检放在事务与令牌消费之前；失败返回 `PRECHECK_REJECTED` 并附 errors 明细，令牌未消费、任务零写入；策略违规沿用 `POLICY_REJECTED` 既有错误码（保持调用方/审计语义，复现过错误码漂移后修正） |
| K-03 | 旧 `_notify` 直接 append JSONL：重复告警刷屏、无脱敏、无分级、无外部通道 | `publisher/notify.py`：`INFO/WARN/CRITICAL` 分级、同类告警 5 分钟去重、递归脱敏（敏感键 `[REDACTED]` + 手机号/验证码）、本地文件兼容 `HIGH` 取值（status/diagnose 不破）、可选 webhook（仅 WARN/CRITICAL，失败只记日志不影响发布）、`notify-test --config` 只读检查；配置硬错误与警告分开 |
| K-04 | 联调揪出的真实一致性缺口 | worker 结果 envelope 原先只有错误结果带 `code`，SUCCESS/DEFERRED 没有，消费方脚本取 `code` 抛 `KeyError`——包装层统一补 `code`；`notify` 段加入热更白名单（emit 每次读 cfg） |

**验证**：314 测试全过；完整联调覆盖 `selftest 23 项 → doctor 16 项 → 预检拦截（MEDIA_REQUIRED、任务数 0、令牌未消费）→ 预检通过 16 项检查 → 发布 SUCCESS/ONLY_SELF → 指标 → ledger 零 mismatch → 告警去重脱敏 → status/diagnose gates → 18 条命令冒烟 → 全量`。

**新增命令**：`publisher precheck --content <id> --accounts <ids>`（只读报告）、`publisher notify-test [--config]`。

**配置**：`precheck.enabled`（默认 true）、`risk_window_seconds`、`risk_max_failures`；`notify.channel`（local/webhook）、`webhook_url`、`dedupe_seconds`、`timeout_seconds`。生产默认开启预检，测试夹具显式关闭并由 `selftest` 的 `precheck_gate` 与 `validate_config` 告警明示。

## v1.5.0 可观测性版（24 个新增回归测试，284 全通过）

按《项目 v1.4.0 开发推进方案》的 **P0 阶段**落地（版本号顺延，避免覆盖已有 v1.4.0 代码）。主题：任务卡住看不出卡在哪、长任务只有租约心跳没有墙钟超时、账本里超时的未提交意图无人巡检。

| 编号 | 复现结果 | 修复 |
| --- | --- | --- |
| J-01 | 无运行指标，只能翻 audit_log 猜 | `metrics_hourly`（小时桶 UPSERT，不随任务数膨胀）+ `task_metrics`（每任务一行样本，30 天保留）；`publisher metrics [--platform --hours]` 给任务量、结果/错误码分布、耗时 P50/P95/P99、最慢 5 个、积压；只在任务结束与 tick 周期写，不进页面操作热路径；`status`/`diagnose` 带摘要 |
| J-02 | 后台心跳持续续租时，页面卡死会**无限等待**（心跳防的是租约过期，不是执行卡死） | 独立 `TimeoutWatchdog` 每 `min(2s, timeout/10)` 按 wall-clock 检查；未提交 → `FAILED/TIMEOUT` 并收敛 effect，已提交 → 只进 `UNKNOWN` 绝不重跑；`release_lease` 带 version+token 条件，迟到的主线程写入被 fencing。默认超时知乎 300s / B站视频 3600s，可配置 |
| J-03 | `effects` 里超时的 `PREPARED` 无人巡检 | `publisher orphans [--apply]` 扫描并标记 `ORPHANED`；worker tick 每 30 分钟自动巡检；`repair --purge-orphans --apply` **只删无任务引用**的 ORPHANED（删有引用的会制造「任务缺 effect」新矛盾）；绝不触碰 SUBMITTED/VERIFIED/UNKNOWN |
| J-04 | 联调揪出的两个真缺陷 | ① `task_timeout_seconds=0.3` 被 `int()` 截成 0 → 看门狗根本不启动，改向上取整且至少 1s；② 看门狗熔断后，主线程迟到的 `on_commit()` 会把 effect 改回 SUBMITTED，造成「任务 FAILED 但 effect=SUBMITTED」的账本矛盾——新增 `db.mark_submit_boundary` 条件标记（effect 仍 PREPARED 且任务仍持有效租约），`on_commit` 改为先校验再标记再迁移 |

**验证**：284 测试全过（含 24 个新增回归）；完整联调覆盖 `selftest 21 项 → doctor 16 项 → metrics 初始 → 门禁拦截 → 签发核对 → 发布链路 → 指标出现 SUCCESS/DEFERRED 与耗时分位 → 孤儿预览/标记/清理 → ledger 零 mismatch → diagnose → 16 条命令冒烟 → 全量`；MCP 仍 11 工具。

**运维提示**：`gateway.metrics_retention_days`、`orphan_scan_interval_seconds`、`task_timeout_seconds` 属热更白名单；改 `lease_seconds`/`publish.mode` 仍需重启 worker。

## v1.4.0 上线闭环版（25 个新增回归测试，260 全通过）

> 说明：该版代码与测试已落主线，但当时 README/版本号/审查报告/打包未落盘；v1.5.0 一并把文档与交付补齐，历史结论不丢。

之前每版结论都有一句「平台层尚未真机核对」，但系统**没有可完成的核对闭环**：YAML 里 `verified: false` 手工改成 true 等于自己盖章，用户跑完 `adapter-test` / `bili-doctor` 后 `onboard` 永远显示未核对。该版把这句边界变成可判定、可完成、会自动失效的事实，并消除扩平台改代码环节。

- `publisher/gateway/verification.py`：核对记录绑定 **spec 文件内容哈希 + 平台 key + 环境指纹 + TTL(默认30天)**；`verify-check --confirm` 人工签发（默认 dry-run）、`verify-status` 查看、`--revoke` 撤销；`STALE_SPEC`/`STALE_ENV`/`EXPIRED`/`REVOKED` 自动失效；证据摘要白名单，绝不写入凭据
- `onboard`/`selftest`/`diagnose` 统一以核对记录判定，手改 YAML 不再能伪造已核对；`selftest` 新增 `verification_gate`
- worker 构造适配器后、prepare 前硬校验：真实平台无有效记录 → `VERIFICATION_REQUIRED` 直接终态化，不重试、不动副作用；仅 mock/测试桩豁免
- `publisher adapter-register --key <key> --apply`：写 `.data/adapters/*.yaml` 声明，进程启动时加载；module/class 限定标识符与固定命名空间，拒绝覆盖内建 key；`default_form`/`get_adapter`/`check_accounts_yaml` 全部从 PLANNED 推导；`scaffold-adapter` 指引改为声明式闭环
- 顺带修两处「看着改了其实没生效」：`Config.verify` 段漏加字段会静默回落默认值；`publisher.adapters` 包把 `registry` 导出成实例，导致插件加载异常被吞、插件从未真正生效（改 `importlib.import_module` 并在 `selftest` 增加 `adapter_plugins` 检查）

**验证**：260 测试全过；默认项目与「已扩 weibo 平台+新账号+插件声明」项目全量均绿；联调覆盖 `NO_RECORD → VERIFICATION_REQUIRED → 人工签发 → onboard 待办收敛 → STALE_SPEC → 重签 → 零改 .py 扩平台 → diagnose`。

## v1.3.0 运行时完善版（29 个新增回归测试，235 全通过）

这一轮盯的是「长驻运行与真实配置」：worker 常驻时改配置不生效、账号时区配了却按 UTC 算配额、accounts.yaml 写错会同步一半、出了问题没有一份能安全发出去的排障快照。**不新增适配器，MCP 仍 11 工具**。

| 编号 | 复现结果 | 修复 |
| --- | --- | --- |
| H-00 | 测试夹具直接照抄用户项目的 `config.yaml`：用户合法改成 `publish.mode: live` 或调过租约后，**233 个测试里 9 个集体误报失败** | `tests/_util.py` 固定受控默认配置覆盖，产品代码对其它合法配置的适应性由热更/契约用例单独覆盖；两种配置状态下全量均 235 绿 |
| H-01 | `sync_from_yaml` 逐条写：非法 platform / 负配额 / 非整数间隔 / 未知时区 / 重复 id 会让前几条已入库、后面炸 `INTERNAL_ERROR`，且非法 platform 会被静默登记 | 新增 `check_accounts_yaml` 全量契约（9 种精确码，校验 id/platform/timezone(IANA)/limits/policy），**整份通过才写库**；`selftest` 复用同一契约，杜绝两处规则漂移 |
| H-02 | 账号 `timezone: Asia/Shanghai` 只用于浏览器指纹，**日配额却按 UTC 日界**：本地今日已发稿件可能被漏计，导致超配额 | `limits_check` 按账号时区的本地日 `[00:00, 次日 00:00)` 换算 UTC 区间比较；时区数据异常时退回旧判据，不让限流失效 |
| H-03 | worker 常驻时改 `config.yaml` 必须重启；`tick_seconds` 在循环外固化，改了也不生效 | `_maybe_reload_config`：按**文件快照逐键 diff**，「校验通过 → 只热更白名单（limits/health/notify、部分 gateway、log_level）」；`publish.mode`、lease/heartbeat、`bilibili` 等安全关键或已初始化的字段明确列入 `requires_restart` 并只告警一次；非法新配置拒绝并沿用旧值；`tick` 返回 `config_reload` 报告 |
| H-04 | 出问题只能人肉拼 `doctor`/`status`/`ledger` 的输出，且不敢直接分享（可能含凭据） | `publisher diagnose [--apply]`：汇聚 selftest/status/onboard/ledger/环境/脱敏审计/任务摘要成一份 JSON，`--apply` 落盘到 `.data/diagnostics/` 且 0600；敏感键值整体 `[REDACTED]`，其余文本过滤 Cookie/Token/手机号/验证码；只读（除报告文件本身） |

**验证**：235 测试全过；默认配置与「live + 非默认限流/租约」两种状态全量均绿；完整联调覆盖 `selftest/doctor → 脏 accounts.yaml 精确拒绝且零写入 → 发布链路 → 真实热更（hot=interval/tick_seconds, restart=publish.mode）→ diagnose 脱敏 → 14 条命令冒烟 → 全量`。

**运维提示**：改 `config.yaml` 后不需要重启 worker 的字段会自动生效；`publish.mode` / `lease_seconds` / `bilibili.*` 改了会收到 `config_restart_required` 通知，**必须重启 worker**。遇到说不清的问题，先 `publisher diagnose --apply` 再分享报告。

## v1.2.0 契约版（17 个新增回归测试，206 全通过）

这一轮的主题是 **「MCP 由大模型驱动，输入必须当不可信对待」** + 「把能不能用变成一条命令」。不新增适配器，MCP 仍 11 工具。

### 4 项推进

| 编号 | 修复前 | 修复后 |
| --- | --- | --- |
| G-01 | `create_content` 零校验：空标题、`metadata="不是dict"`、`tags="A,B"`、`media` 非列表都能写进账本，直到 worker 才炸（`json.loads` 拿到字符串后 `.get` 抛 AttributeError） | 新增 `input_contract`：入口类型/明显非法校验，抛带精确错误码的 `InputContractError`（`BAD_TITLE`/`BAD_BODY`/`BAD_MEDIA`/`BAD_TAGS`/`BAD_COVER`/`BAD_METADATA`/`BAD_ACCOUNT_IDS`/`BAD_TOKEN`/`BAD_SCHEDULE_AT`），**拒绝时不写任何行**；`create_content` 与 `enqueue` 全部接入。业务规则仍归适配器/YAML，避免两处规则漂移。`create_draft` 额外返回 `media_check` 早期提示（媒体文件缺失） |
| G-02 | CLI 异常边界有洞：`_ctx()` 的 DB 损坏抛裸 `DatabaseError` 栈；命令内未预期异常（如 `accounts.yaml` 语法错）抛裸 traceback，stdout 混入非 JSON | 启动期统一 `DB_UNAVAILABLE`；命令执行统一 `INTERNAL_ERROR`，栈只进 **stderr**，stdout 永远一个结构化 envelope；契约错误返回精确码。退出码区分 2（拒绝）/3（内部错误） |
| G-03 | MCP 工具遇到未预期异常会把裸异常抛给 IDE 侧，模型拿到不可判定的结果 | 全部 11 个工具接 `safe_tool` 包装（`functools.wraps` 保留签名），契约错误返回精确码、其余返回 `TOOL_ERROR`；`hint` 放在 envelope 的 `details` 里，不改返回结构 |
| G-04 | 「确保可以使用」没有一条可执行的自检命令，只能靠人跑一堆命令拼判断 | 新增 `publisher selftest`：17 项**只读**自检，覆盖配置/表/DB 事务/账号 YAML/两份选择器/适配器注册/`publish_mode`/幂等键唯一/`claimable` 账号串行/账本一致/令牌与会话/依赖/chromium/MCP 配置；`passed` 只看 ERROR，WARN 明确列出外部依赖与人工核对待办，**不伪装全绿**；不写 audit、不提交任何探针 |

开发中还抓到并修了一个真实错误：`ToolEnvelope` 没有 `hint` 字段，`safe_tool` 初版会二次抛 `TypeError`；改用既有的 `details` 承载，保持 envelope 结构稳定。

### 验证

206 测试全过；完整联调：`未 init selftest(failed) → init → selftest(passed) → doctor/onboard → mcp-config --apply 后 WARN 减少 → MCP 三类脏输入精确拒绝 → CLI --meta 非法结构化拒绝 → 发布链路 SUCCESS/ONLY_SELF → 注入账本矛盾使 selftest 报 ledger_consistent → repair --apply → selftest 恢复 → 14 条命令冒烟全部合法 JSON 且 rc=0 → 全量 206 测试`。

**推荐起手式**：解压 → `uv sync` → `publisher init` → **`publisher selftest`**（本地代码契约必须 `passed: true`）→ `publisher onboard`（照待办做外部核对）→ `publisher mcp-config --apply` → Trae 启用项目级 MCP。

## v1.1.0 终审版（17 个新增回归测试，189 全通过）

又做了一轮「能不能真的用、有没有错」的审查：按 README 全命令冒烟、状态机故障注入、落地路径复核。修掉 7 类问题，全部先复现再修，**不新增适配器、MCP 仍 11 工具**。

| 编号 | 复现结果 | 修复 |
| --- | --- | --- |
| F-01 | 任务 `FAILED`/`CANCELLED` 后 `effects.state` 永久残留 `PREPARED`，账本看起来像「尚未提交的意图」，`prune` 还会一直保护它 | 新增 `db.conclude_effect`（仅在 PREPARED 时收敛，绝不覆盖 SUBMITTED/VERIFIED/UNKNOWN）；worker 4 个 FAILED 分支与 `cancel_task` 全部接入 |
| F-02 / F-06 | `ledger` 只遍历展示用的最近 20 条任务做 mismatch，**历史不一致被静默漏掉**；判据也过窄 | 新增 `db.ledger_mismatches` 全表双向对账（缺 effect / SUCCESS 未验证 / 未知态仍 PREPARED / 终态与已提交矛盾 / 终态未收敛 / 孤儿 effect）；`ledger` 返回 `checked_tasks` 与 `mismatch_count` |
| F-03 | 提交后租约被接管时，`_on_error` 仍无条件把 effect 改 `UNKNOWN`，与接管方并发写权威事实源 | 检查 `release_lease` 返回值，失败则只告警并返回 `LOST_LEASE`，不动 effect（SUBMITTED 本身已足够阻止重跑） |
| F-04 | `RETRY_WAIT → QUEUED` 提升无状态条件、无审计，状态变化不可追溯 | 改为带 `status`/`lease_token` 条件的 UPDATE + `promote_retry_wait` 审计 |
| F-07 | `onboard` 的 chromium 探测只扫 `Path.home()/.cache`，且只看完整 chromium；**缓存目录由环境变量指定、或只装了 headless shell 时会误报「未安装」** | 改用 Playwright 自己的 `executable_path`（尊重 `PLAYWRIGHT_BROWSERS_PATH` 与版本），同时识别 `chromium_headless_shell`，note 说明缺哪个文件 |
| F-08 | 新对账判据会暴露升级前的历史残留，但**没有修复路径**，用户看到 mismatch 会卡住 | 新增 `publisher repair [--apply]`：默认 dry-run，只收敛「终态 + PREPARED」这类安全项；已提交 effect、缺 effect、孤儿、未知态一律只报告不自动改；`ledger` 的 `hint` 与 `status` 的 `hints` 会指向它 |

（另修了本轮开发中 `repair_ledger` 一处 `UnboundLocalError`，由新增回归测试当场抓到。）

**验证**：189 测试全过；`ledger 报 1 处 → repair 预览 → repair --apply → remaining=0 → ledger 归零` 闭环跑通；14 条 CLI 命令冒烟无裸异常（rc=0）；干净项目与「已落地」状态全量均绿；主链路 `SUCCESS/ONLY_SELF`、MCP 11 工具、backup/restore-drill 不受影响。

**升级提示**：从旧版数据升级后第一次 `publisher ledger` 可能报出历史 `PREPARED` 残留，跑 `publisher repair`（预览）→ `publisher repair --apply` 即可，纯本地账本收敛，**不产生任何平台动作**。

## v1.0.0 落地版（15 个新增回归测试，172 全通过）

这一轮不再加发布能力，而是把「拿去用」的最后几步做成可执行命令，并修掉 4 个真实缺陷。MCP 仍 11 工具，适配器仍 2 个。

### 4 个真实缺陷

| 编号 | 复现结果 | 修复 |
| --- | --- | --- |
| D-01 | `status.approvals_active` 拿 ISO 字符串比 `approvals.exp`（REAL epoch 秒），**活跃审批数恒为 0** | 改用 `time.time()` 比较 |
| D-02 | `prune` 只看 `publish_tasks.evidence`，**`effects.evidence` 里的证据会被删**（UNKNOWN 任务无法复盘/裁决） | 递归收集两层账本的 evidence，未收敛 effect 的证据一律保护 |
| D-03 | MCP `create_draft` 重复调用**无限堆积本地 drafts 记录** | 同一 `(content, account)` 只登记一条，返回 `existing: True` |
| D-04 | MCP Server 启动时配置非法/DB 不可用只抛裸异常，IDE 侧只看到 "Server exited" | 接入 `validate_config`，stderr 输出结构化 `CONFIG_INVALID` / `DB_UNAVAILABLE`（绝不占 stdout） |

另修：重复 `setup_logging` 泄漏日志文件句柄（ResourceWarning 已清零）；`pyproject.toml` 改为自动发现包，`scaffold-adapter` 生成的新模块可被打包安装。

### 3 个落地命令

| 命令 | 作用 |
| --- | --- |
| `publisher onboard` | **一屏上线清单**（11 项）：逐项给出已完成/待办 + 该跑什么命令，`ready` 与 `required_remaining` 直接可读；**完全只读**，非法配置/未初始化时也能跑 |
| `publisher mcp-config --apply` | 把 `.trae/mcp.json` 的 `/abs/path/to/...` 占位符替换为**真实绝对路径**，检查 `command` 无空格、项目根与 accounts.yaml 存在；不加 `--apply` 只预览 |
| `publisher scaffold-adapter --platform weibo --form dynamic [--backend] --apply` | 生成新平台适配器的 Python + YAML + 契约测试 3 个文件，并给出**注册步骤文本**（不自动改 `registry.py`）；生成物标 `verified: false`、`publish/verify` 抛 `NotImplementedError`，不会被误当作可发布 |

`scaffold-adapter` 生成的契约测试**真的能跑**（从任意 cwd 自定位项目根）；已有文件时不覆盖并返回 `FILES_EXIST`。生成后按 `REGISTER` 说明人工接入，扩平台从"架构能力"变成"可操作步骤"。

### 验证

干净项目与「已 `mcp-config --apply` + 已 `scaffold-adapter --apply`」两种状态下全量测试都全绿（172 / 175）；完整联调：`init → doctor(16) → onboard(6 项待办) → mcp-config --apply → onboard(5 项) → scaffold + 生成契约测试 3 例通过 → 发布链路 SUCCESS/draft/ONLY_SELF → status / ledger 零 mismatch / restore-drill ok → MCP 11 工具 → 全量测试`。

**推荐起手式**：解压 → `uv sync` → `publisher init` → `publisher selftest` → `publisher onboard`（照着待办逐条做）→ `publisher mcp-config --apply` → Trae 启用项目级 MCP。

## v0.9 运维完善清单（20 个新增回归测试，157 全通过）

这一轮专治「配置写了没实现 / 配错就静默卡死 / 运维看不清状态」，每项先复现再修：**不新增适配器、不扩 MCP 调用面（仍 11 工具）**。

| 编号 | 复现结果（修复前） | 修复 |
| --- | --- | --- |
| C-01 | `publish.mode: auto_publish` 被接受并写入任务，worker 只能把它判 `FAILED`；`quiet_hours: ["bad","07:00"]` 让 worker 每轮 tick 抛 `ValueError`；`["02:00","02:00"]` 变成全天静默、任务永远 `DEFERRED` | 新增 `config.validate_config`：枚举/时间格式/正数范围/jitter/退避阶梯硬校验；CLI 非 `init`/`doctor` 命令遇非法配置返回 `CONFIG_INVALID` 并拒绝执行；`doctor` 加 `config_valid`（16 项） |
| C-02 | `_in_quiet_hours` 无防御，格式错直接抛异常 | 起止相同＝不启用静默；格式错返回 `False` + warning，不再拖垮 worker；`notify.channel` 非 `local` 给出不会被静默忽略的 WARN |
| C-03 | `claimable_tasks(limit=2)` 先 SQL LIMIT 再按账号去重：最老的 2 条同属一个账号时只返回 1 个账号，其它账号整轮**饿死**；且同秒任务的「最早一条」因 `created_at` 秒精度 + 随机 uuid 而**随机** | 改为窗口函数按账号取首条再 LIMIT，`limit` 语义＝`max_parallel_accounts`；改用 SQLite `rowid` 排序保证 FIFO 确定性 |
| C-04 | **`gateway.screenshot_retention_days: 7` 只有配置、没有任何实现**（配置幻觉），截图/尝试记录/备份无限增长 | 新增 `publisher prune`：默认 dry-run，`--apply` 才删；按保留期清理截图与终态任务的 `task_attempts`，按 `--keep` 保留最近 N 份备份；**未收敛任务引用的证据一律保留**；审计日志不在清理范围 |
| C-05 | 没有一屏总览，排障要在 `doctor`/`ledger`/`tasks`/`login --status` 之间来回切 | 新增 `publisher status`：账号状态分布与冷却、任务状态分布与 UNKNOWN/在途 ID、活跃审批、待办登录会话、未核对选择器、备份、近期 HIGH 告警，并生成**下一步命令建议**；纯只读 |

**新增命令**：`publisher status` / `publisher prune [--apply] [--days N] [--keep N]`。

**验证**（干净沙盒）：`init → doctor(16) → status → 非法 quiet_hours 返回 CONFIG_INVALID → 正常全链路 SUCCESS/draft/ONLY_SELF → prune dry-run/apply → status 收尾 → ledger 零 mismatch → restore-drill ok`；157 测试连跑 3 轮全过（验证 FIFO 修复确无随机性）。

## v0.8 完善清单（12 个新增回归测试，137 全通过）

在审查修复版基础上继续做状态一致性、配置生效、输入校验与可观测性，不扩功能面（MCP 仍 11 工具）：

| 编号 | 问题 | 修复 |
| --- | --- | --- |
| B-01 | **提交后登录态失效**：`_on_error` 把 `AUTH_EXPIRED` 排在 `crossed` 之前，已提交任务被降级 `NEED_LOGIN`；人工登录后 `resume` 会重新排队，与「已越过提交边界禁止重跑」冲突，且给出错误的操作建议 | `crossed` 判断提前；账号照常降级 `NEED_LOGIN` 并通知，任务保持 `UNKNOWN` 等 `reconcile` |
| B-02 | **改 `accounts.yaml` 不生效**：`upsert_account` 是 `INSERT OR IGNORE`，`daily_quota`/`min_interval`/`enabled`/`display_name` 改了重新 sync 仍用旧值 | 新增 `db.sync_account_config`，只更新版本化配置列；`status`/凭据/冷却/`last_publish_at`/`risk_score` 不覆盖 |
| B-03 | **全部账号被 skip 仍返回 `ok=True` 且消费令牌**：人工以为已入队，令牌却没了 | 返回 `NO_TASKS_CREATED` 且**不消费令牌**，修好账号后 TTL 内可重试 |
| B-04 | **`schedule_at` 无校验**：「明天下午」被静默写入 `next_run_at`，与 UTC ISO 字符串比较永远不成立，任务静默卡死 | `normalize_schedule_at` 统一转 UTC aware ISO（支持 `Z`/无时区/带偏移）；非法返回 `BAD_SCHEDULE_AT` 且不消费令牌 |
| B-05 | **登录会话堆积**：MCP `request_login` 插入 `WAITING_HUMAN` 后从不收敛，重复调用堆积无限待办 | `db.expire_login_sessions` 过期收敛；`request_login` 把同账号旧待办置 `SUPERSEDED`；`run_login` 完成后收敛为 `COMPLETED` |
| B-06 | **证据级别表述含糊**：人工裁决只有 URL 证据时 `evidence_matched=False` 容易被读成「裁决无效」 | 改为 `strong_field_match` + `min_strong` + `evidence_level: url_only_manual/multi_field`，`reconcile` 返回体给出明确说明 |
| B-06b | **doctor 看不到「未核对」**：上次审查把 YAML 标成 `verified: false`，但自检里没有对应项 | 新增 `selectors_verified`（WARN，直接列出未核对文件与操作命令）、`login_sessions`（WARN）；`doctor` 现 15 项 |

**验证**（干净沙盒）：`init → doctor(15) → 改 yaml 后 quota=42 生效 → NO_TASKS_CREATED → BAD_SCHEDULE_AT → 合法 schedule 不被提前认领 → 正常全链路 SUCCESS/ONLY_SELF → ledger 零 mismatch → restore-drill ok`；137 测试全过。

## v0.7 审查修复清单（全面审查，详见《代码审查报告.md》）

逐文件审查 57 个文件 / 约 6700 行，修复 12 类问题，其中 4 个 P0：

| 编号 | 问题 | 修复 |
| --- | --- | --- |
| A-01 | reaper 只看 tasks 表，崩在 `set_effect_state(SUBMITTED)` 与 `transition(VERIFYING)` 之间会**重复发布** | 以 `effects` 表为权威事实源，已提交一律进 `UNKNOWN` |
| A-04 | 模式只绑令牌不写任务，draft 审批 + `worker --live` 可**越权公开发布** | `publish_tasks.publish_mode`；worker 以任务模式为准；`--live` 拒绝（`MODE_OVERRIDE_FORBIDDEN`） |
| A-05 | `content_hash` 不含媒体/标签/封面/平台参数，批准后内容可被改 | `payload_digest` 绑定全部载荷，两次校验，缺摘要即拒 |
| A-07 | 多进程并发时 `journal_mode` 循环降级，最坏落到 **MEMORY 内存库丢数据** | 只读当前模式、仅首次尝试 WAL、检测到 memory 拒绝启动 |
| A-02/03 | 提交边界迁移失败仍提交；reaper 与心跳竞态 | 迁移失败中止提交；条件 UPDATE 带 version/token/lease_until |
| A-06 | 取消/裁决可与在途 worker 并发写 | `TASK_IN_FLIGHT` 拒绝在途操作 |
| A-08/09/10 | 负数误判接口错误码；日志 filter 破坏 `%d`；裁决 URL 无平台校验 | 已登记码白名单；先格式化再脱敏；URL 域名与已有证据校验 + 强字段记录 |
| A-11/12 | 测试全用桩、真实 factory 未测；B站走错登录路径；未 init 报错含糊 | 真实 factory 端到端测试；`WRONG_LOGIN_PATH`；`NOT_INITIALIZED` |

另修：`biliup renew` 误判、能力缓存按二进制指纹、参数支持逐项核对、Protocol 签名、MCP 死参数、`.env.example` 路径。

**三处「AI 幻觉」已清除**：两份 YAML 伪造的 `last_verified` 日期改为 `null` + `verified: false`；「已核对 biliup Usage」改为「依据公开资料推断，启动时逐项核对 `--help`」；README 措辞区分「本地逻辑已验证」与「外部平台未验证」。

### 上线前本机核对（先跑 `publisher onboard`，它会按当前状态列出实际待办）

沙盒无 chromium / 网络 / biliup / fastmcp 实装，以下**必须在本机做**，系统设计成「未核对就拒绝危险动作」：

1. `uv sync && python -m playwright install chromium`
2. 装 biliup，`publisher bili-doctor` 核对 `--help` 参数与 `supports_only_self`（非 True 时「仅自己可见」投稿直接失败，不降级为公开）
3. `publisher adapter-test --account acct_zhihu_001` 核对真实创作页选择器；通过后填 `last_verified` 并置 `verified: true`
4. `publisher login --account <知乎号>` / `publisher bili-login --account <B站号>` 人工扫码登录
5. `publisher gate-test --a <号A> --b <号B>` 确认 profile 无串号；B站用 `bili-doctor` 核对独占 cookie 文件
6. `publisher init → doctor → approve --show`，人工确认清单后再签发令牌，保持 `publish.mode: draft`

## v0.6 改进清单（完善版）

| 改进 | 落地 |
| --- | --- |
| **修复真 bug** | `Config` 缺 `publish` 字段，导致 config.yaml 的 `publish.mode` 从未生效（审批令牌永远按 draft 签发）；补齐并加回归测试 |
| **账号级发布策略** | `accounts.yaml` 支持 `policy.max_visibility: draft/only_self/public`；`enqueue` 与 worker **各校验一次**，令牌绑定策略摘要，策略改严后旧令牌立即失效；模型无法用参数绕过 |
| **审批差异可视化** | `publisher approve --show` 输出规范化标题/摘要、标签、封面哈希、媒体名、平台参数、账号显示名、可见性、预计副作用、与上次审批的逐字段 diff 与警告；原始富文本不渲染成可点击内容；签发时把同一 challenge 存入 `approvals.challenge` 并写入审计 |
| **B站可见性语义修正** | B站没有网页「存草稿」：draft 模式实际是 `is_only_self=1` 投稿，因此策略层按 `only_self` 判定，不再记成 draft 绕过上限；`visibility_from_result` 让 `is_only_self` 优先于 `PENDING` |
| **平台回查器** | 新增 `verify.py`：至少 **2 个强字段**（resource_id / title_hash / time_window）命中才收敛，同名旧稿不会被误判成本次成功 |
| **可见性状态细分** | `publish_tasks.visibility`：`SUBMITTED / REVIEWING / ONLY_SELF / PUBLIC / REJECTED / UNKNOWN`；「点击成功」「审核中」「仅自己可见」「已公开」分开表达；`reconcile` 默认保守 `SUBMITTED`，不谎称公开；`visibility --task [--set]` 查/人工修正 |
| **灾备恢复演练** | `publisher restore-drill`：只读备份快照做 `integrity_check`、表集合、effect/task 幂等键对账、SUCCESS 未 VERIFIED 检测，报告落 `.data/drills`，**绝不写生产库** |
| **枚举补全** | `TaskStatus` 补 `LEASED/UNKNOWN`，`ErrorCode` 补 `POLICY_REJECTED/LEASE_EXPIRED/SUBMIT_BOUNDARY_CROSSED/MANUAL_RESOLVED/CANCEL_REQUESTED_VERIFYING`，状态机自洽 |
| **不扩调用面** | MCP 工具仍为 11 个；全部新增能力走本地 CLI / 服务端硬约束，不给模型新增写工具 |

### 新增命令（v0.6）

`approve --show` / `policy` / `visibility --task [--set]` / `restore-drill [--path] [--keep]`；`reconcile` 增 `--visibility`。

`accounts.yaml` 示例已内置两个受限账号：`acct_zhihu_002` 只能草稿、`acct_bili_002` 只能仅自己可见。

## v0.5 改进清单（相对 v0.4：P1-3 + P2 收尾）

| 改进 | 落地 |
| --- | --- |
| 后台心跳续租 | `Heartbeat` 每 `lease/3` 用**独立 SQLite 连接**续租，进程存活期间长上传不会被 reaper 误判死亡；进程真死则心跳随之消失，租约正常过期；`process()` 用 try/finally 保证停线程 |
| profile 锁安全自检 | 新增 `profile_check.py`：写网关自己的 owner（pid + profile 路径），用 `/proc/<pid>/cmdline` / `ps` 核对 Chromium 是否仍持有 `--user-data-dir`；**只报告、绝不删除** `Singleton*`；明确孤儿才把账号降级 `NEED_PROFILE_RECOVERY` |
| 优雅关闭 | `SessionManager.acquire` 顺序固化为 `context.close() → pw.stop() → 清 owner → 释放 flock`；worker 注册 SIGINT/SIGTERM 只置标志，不打断正在执行的浏览器会话；停止新认领后自然收尾 |
| 账号冷却窗口 | `accounts` 加 `cooldown_until / cooldown_reason / risk_score`；风控/登录失效按 `base × 2^min(score,4)` 指数冷却（上限 24h），账号级不扩散全局；`limits_check` 拦截冷却账号，容忍时钟回拨 |
| 一致性备份 | `publisher backup` 用 SQLite **backup API** 固化 WAL 内容，不直接复制单文件；备份文件 0600；`doctor` 提示定期备份 |
| 脱敏审计导出 | `publisher export-audit` 输出 JSONL，正则脱敏 Cookie/Token/SESSDATA/密钥类字段 |
| 选择器版本化 | 两份 YAML 加 `schema_version / last_verified / selector_policy: css_only`；`spec_util.load_spec` 拒绝不支持版本与非 CSS 策略，`assert_css_selector` 拒绝 JS 伪协议；失败截图诊断里带配置身份，证据链也带版本 |
| 通知开关 | worker 高风险通知（`need_login` / `account_cooldown` / `reconcile_required` / `leases_reaped` / 停机）受 `notify.enabled` 控制，写 `.data/logs/notifications.jsonl` + stderr，不含凭据 |

### 新增命令 / 工具（v0.5）

`profile-check [--account] [--report-only] [--clear]` / `backup [--path]` / `export-audit [--path]` / `cooldown [--account] [--clear]`
CLI 总数与状态查询仍保持"写操作止于本地/Worker"的分层；MCP 工具数保持 11 个不变（无新增高风险调用面）。

## v0.4 改进清单（相对 v0.3）

### P0 防重复公开与崩溃误恢复

| 改进 | 落地 |
| --- | --- |
| 双层账本 | 新增 `effects` 表，与任务共用业务幂等键；`PREPARED → SUBMITTED → VERIFIED / UNKNOWN` |
| 租约与 fencing | `publish_tasks` 加 `lease_token / lease_until / heartbeat_at / owner / version`；所有迁移走条件 UPDATE，旧 worker 无法覆写新状态 |
| 独立 reaper | `RUNNING`（未提交）过期 → `QUEUED` 安全重排；`VERIFYING / effect=SUBMITTED` 过期 → `UNKNOWN`，**绝不重跑** |
| 提交边界精确到动作 | 适配器 `on_commit` 钩子在「真正点按钮 / 执行 biliup 命令」前写 effect，填表阶段失败仍可重试，不误判未知态 |
| 审批令牌加固 | 256-bit CSPRNG、只存哈希、单次原子消费、绑定 `content_hash + account_ids + publish_mode + policy_version`、可撤销 |
| 账号级隔离 | `claimable_tasks` 单轮每账号只返回一个；生产路径**每任务构造新适配器实例**，取消单例 `bind_account` 跨任务共享可变状态 |
| 原子入队 | 令牌消费 + effect 意图 + 任务插入在同一 `BEGIN IMMEDIATE` 事务，失败整体回滚 |

### P1 可恢复性与证据链

- **登录恢复闭环**：`NEED_LOGIN` 不再是不可恢复等待态，`resume` / `resume_login_recovery` 会健康确认后复用原业务幂等键重新入队；已提交任务转 `UNKNOWN` 等人工裁决，`attempt` 不因登录失效增长。
- **未知态收敛**：`reconcile` 判成功必须给平台 URL 作为证据；`requeue` 在 effect 已提交时被拒；`cancel` 对已越界任务返回 `CANCEL_REQUESTED_VERIFYING`。
- **证据包**：`evidence` 命令 / `get_task_status` 返回 `effect_state`、平台 URL、验证时间、后端与 attempt 记录。
- **本机通知**：高风险事件（租约被接管、需登录、需裁决）写 `.data/logs/notifications.jsonl` + stderr，不含凭据。
- **biliup 能力探测**：按 `biliup upload --help` 指纹缓存 `supports_only_self` / version；「仅自己可见」不可确认时**直接失败，绝不降级为公开投稿**。
- **风控语义**：`-352/-412/-799` 发生在提交边界之后时停止自动写操作、收敛 `UNKNOWN`，不换 UA/签名/代理绕过；发生在提交前才走 30m→2h→24h 阶梯退避。
- **结构化错误**：worker 返回 `code / message / retryable / account_safe / phase`；MCP 工具封套同步扩展。
- **双层账本对账**：`ledger` 快照任务与 effect 状态，输出 `mismatches` 与审批令牌列表。

### 新增命令 / 工具

CLI：`reconcile` / `reaper` / `revoke` / `evidence` / `ledger`
MCP（共 11 个）：新增 `resume_login_recovery`、`revoke_token`；`get_task_status` 附带证据与下一步动作。

`approve` 签发的令牌现在写 SQLite `approvals` 表（不再是单文件），可用 `revoke --all` 做全局 kill-switch。

## 状态机与恢复规则

| 状态 | 含义 | 崩溃后 |
| --- | --- | --- |
| `QUEUED` | 可执行 | 无损 |
| `LEASED` / `RUNNING` | 已认领 / 填表上传中（effect=`PREPARED`） | 租约过期 → `QUEUED` 安全重排 |
| `VERIFYING` | 已越过提交边界 | 租约过期 → `UNKNOWN`，**禁止重跑** |
| `NEED_LOGIN` | 等人工登录 | `resume` 后复用业务键重新入队 |
| `NEED_PROFILE_RECOVERY` | 疑似孤儿 profile 锁 | 人工确认清理后 `profile-check --clear` |
| `UNKNOWN` | 外部结果不可判定 | 仅 `reconcile` + 平台证据可收敛 |
| `SUCCESS` / `FAILED` / `CANCELLED` | 终态 | 不可逆 |

判成功必须回查到 URL / 成功文案；「审核中」「仅自己可见」「已提交」与「已公开」分开表达，不混写。
平台回查至少 2 个强字段命中才收敛：resource_id（BV/文章 ID）、title_hash（规范化标题）、time_window（本轮投稿时间窗）。
`visibility` 列才是「对外可见性」的事实源，`status=SUCCESS` 只表示投递动作已确认完成。

## 完整工作流

```bash
# 知乎：有头浏览器扫码/验证码；B站：交互式 biliup login
python -m publisher.cli login --account acct_zhihu_001
python -m publisher.cli bili-login --account acct_bili_001
python -m publisher.cli login --status

# 内容 → 预览 → 人工审批 → 原子入队
CID=$(python -m publisher.cli content --title "示例" --file article.md --tags Python | jq -r .content_id)
python -m publisher.cli preview --content "$CID" --account acct_zhihu_001
TOKEN=$(python -m publisher.cli approve --content "$CID" --accounts acct_zhihu_001 | jq -r .confirm_token)
python -m publisher.cli publish --content "$CID" --accounts acct_zhihu_001 --token "$TOKEN"

# B站视频（--media 必填本地视频，--meta 覆盖分区/版权）
CID=$(python -m publisher.cli content --title "视频标题" --body "简介" \
  --tags 测试 Python --media /abs/a.mp4 --meta '{"tid":21,"copyright":1}' | jq -r .content_id)
TOKEN=$(python -m publisher.cli approve --content "$CID" --accounts acct_bili_001 | jq -r .confirm_token)
python -m publisher.cli publish --content "$CID" --accounts acct_bili_001 --token "$TOKEN"

# 消费队列（另开终端常驻）
python -m publisher.cli worker            # 常驻；worker --once 单轮
```

`jq` 可换成 `python -c "import sys,json;print(json.load(sys.stdin)['content_id'])"`。

**故障处理速查**

```bash
python -m publisher.cli ledger --effect-state UNKNOWN     # 对账
python -m publisher.cli evidence --task <task_id>
python -m publisher.cli reconcile --task <id> --outcome success --url https://.../p/123
python -m publisher.cli reconcile --task <id> --outcome failed --note "平台未收录"
python -m publisher.cli reaper                            # 手动接管过期租约
python -m publisher.cli resume --account <id>             # 登录后恢复挂起任务
python -m publisher.cli revoke --all                      # 紧急收窄授权面
python -m publisher.cli profile-check                    # profile 锁自检（只报告）
python -m publisher.cli profile-check --account <id> --clear  # 人工清理后解除降级
python -m publisher.cli cooldown --account <id>          # 查看账号冷却
python -m publisher.cli backup                          # 一致性快照
python -m publisher.cli export-audit                     # 脱敏审计导出
python -m publisher.cli approve --content <id> --show    # 签发前看确认清单/差异
python -m publisher.cli policy --account <id>            # 看账号可见性上限
python -m publisher.cli visibility --task <id>           # 看任务可见性（含证据）
python -m publisher.cli restore-drill                    # 备份恢复演练
python -m publisher.cli selftest                         # 一键只读自检：本地契约/状态不变量
python -m publisher.cli diagnose --apply                # 生成可安全分享的脱敏排障包
python -m publisher.cli precheck --content <id> --accounts <ids>  # 入队前只读预检
python -m publisher.cli notify-test [--config]     # 验证告警通道
python -m publisher.cli metrics [--platform zhihu --hours 24]   # 运行指标
python -m publisher.cli orphans [--apply]          # 孤儿 effect 巡检
python -m publisher.cli verify-status             # 本机核对记录状态（只读）
python -m publisher.cli verify-check --key zhihu.article --confirm  # 人工签发核对
python -m publisher.cli onboard                          # 上线清单：还差哪几步（只读）
python -m publisher.cli mcp-config --apply                # 生成 Trae MCP 绝对路径配置
python -m publisher.cli scaffold-adapter --platform weibo --form dynamic --apply  # 扩平台骨架
python -m publisher.cli status                           # 一屏总览 + 下一步建议（只读）
python -m publisher.cli prune                            # 清理预览（dry-run）
python -m publisher.cli prune --apply --keep 3           # 真正清理，保留最近 3 份备份
python -m publisher.cli repair                           # 账本残留修复预览（无平台动作）
python -m publisher.cli repair --apply                    # 收敛可自动修复的账本状态
python -m publisher.cli pause / resume --all
python -m publisher.cli probe --force
python -m publisher.cli mark-need-login --account <id>    # 故障注入
python -m publisher.cli gate-test --a acct_zhihu_001 --b acct_zhihu_002  # 仅浏览器型账号
```

**不产生任何动作**：

```bash
python -m publisher.cli adapter-test --account acct_zhihu_001 --render-only
python -m publisher.cli adapter-test --account acct_bili_001 --media /abs/a.mp4   # 只打印命令
```

## 接入 Trae

1. 把 `.trae/mcp.json` 里的 `/abs/path/to/publisher-skeleton` 换成本机绝对路径。
2. Trae：设置 → MCP → 启用「项目级 MCP」。
3. 另开终端跑 `python -m publisher.cli worker`（MCP Server 不持有浏览器）。
4. Agent 里说：「列账号」→「把这段发到知乎主号 / 给 B站主号投稿，先预览」→ 人工 `publisher approve` →「用令牌提交」→「查任务状态」。

`publish` 缺 `confirm_token` 只返回 `APPROVAL_REJECTED`；令牌 10 分钟过期、单次有效、绑定内容与账号，模型无法自行签发或用同一令牌重放。
`resume_login_recovery` 只在人工完成本机登录后调用；`revoke_token` 是保护性工具，不触发发布动作。
不向模型暴露通用 `navigate / click / eval / export_cookies / run_shell`。

配置约束：`command` 不能含空格，程序与参数分开写在 `args`；`env` 值必须是字符串且**不要放 Key/Token**；只为可信工作区启用项目级 MCP；stdio 传输下日志只进 stderr / 文件。

## 配置要点

```yaml
gateway:
  tick_seconds: 2
  max_parallel_accounts: 2      # 单轮取任务数（账号级串行）
  lease_seconds: 1800           # 须覆盖一次上传 P95；后台心跳每 lease/3 续租
  heartbeat_enabled: true
  max_attempts: 3
publish:
  mode: draft                   # draft | live；写入审批令牌
approval:
  token_ttl_seconds: 600
health:
  cooldown_base_seconds: 600    # 风控指数冷却基数；上限 24h
  login_cooldown_seconds: 300
notify:
  enabled: true
  channel: local                # 高风险事件写 notifications.jsonl
bilibili:                       # 覆盖 selectors/bilibili.video.yaml
  # type: biliup | mock
  # is_only_self: true
```

## 目录增量（v0.4 → … → v1.4 → v1.5 → v1.6）

```
# v1.6 新增：
publisher/gateway/precheck.py    # P1 入队前只读预检（规则来自 selector YAML）
publisher/notify.py              # P2 分级告警（脱敏/去重/本地+可选 webhook）
tests/test_precheck_notify.py    # 30 个预检与告警回归测试
publisher/gateway/queue.py       # enqueue 接入预检，失败不消费令牌/不写任务
publisher/gateway/worker.py      # 结果 envelope 统一 code；_notify 走分级告警
publisher/gateway/selftest.py    # notify_config / precheck_gate（共 23 项）
publisher/gateway/diagnostics.py # 报告含 gates 段

# v1.5 既有：
publisher/gateway/observability.py  # 指标/超时看门狗/孤儿巡检（P0）
tests/test_observability.py         # 24 个可观测性回归测试
publisher/gateway/worker.py          # 包装层指标+看门狗、tick 周期巡检、提交边界条件标记
publisher/db.py                     # metrics_hourly/task_metrics、mark_submit_boundary、任务时间列
publisher/gateway/selftest.py       # orphan_effects / metrics_tables 检查（共 21 项）
publisher/gateway/diagnostics.py    # 报告含 metrics 摘要
publisher/cli.py                    # metrics / orphans / repair --purge-orphans

# v1.4 新增（代码已落主线，本版补齐文档）：
publisher/gateway/verification.py   # 本机核对记录账本（spec 哈希+环境指纹+TTL）
publisher/adapters/plugins.py       # 声明式插件加载 / adapter-register
tests/test_launch_closure.py        # 25 个上线闭环回归测试

# v1.3 既有：
publisher/gateway/diagnostics.py     # 脱敏排障包（selftest+status+onboard+ledger+审计快照）
tests/test_runtime_maturity.py       # 29 个运行时完善回归测试（H-00..H-04）
tests/_util.py                       # 夹具固定受控默认配置，隔离用户项目配置
publisher/gateway/input_contract.py  # check_accounts_yaml 全量契约
publisher/account/registry.py        # 先整份校验再写，杜绝部分写入
publisher/gateway/worker.py          # 时区日界 + 受限白名单配置热更

# v1.2 既有：
publisher/gateway/input_contract.py  # 入口数据契约校验
publisher/gateway/selftest.py        # 17 项一键只读自检
tests/test_contract_boundary.py      # 17 个契约/异常边界/自检回归测试
publisher/cli.py                     # 统一结构化异常边界 + selftest 命令
mcp_server.py                        # safe_tool 包装 11 个工具

# v1.1 既有：
tests/test_final_audit.py      # 17 个终审回归测试（F-01..F-08）
publisher/cli.py               # repair 命令、ledger 全表对账与 hint
publisher/db.py                # ledger_mismatches / conclude_effect
publisher/gateway/maintenance.py  # repair_ledger、status 对账提示

# v1.0 既有：
publisher/onboarding.py            # onboard / mcp-config / scaffold-adapter
tests/test_landing.py              # 15 个落地项回归测试（D-01..D-04, E-01..E-03）
publisher/cli.py                   # 3 个落地命令 + 诊断白名单
mcp_server.py                     # 启动结构化诊断
pyproject.toml                    # 自动发现包

# v0.9 既有：
publisher/gateway/maintenance.py   # status 聚合 + prune 保留期清理
tests/test_ops_maturity.py         # 20 个运维完善回归测试（C-01..C-05）
publisher/config.py               # validate_config 启动校验

# v0.8 既有：
tests/test_refinement.py        # 12 个完善项回归测试（B-01..B-07）

# v0.7 既有：
tests/test_audit_fixes.py       # 24 个缺陷回归测试（对应审查报告 A-01..A-12）
../代码审查报告.md               # 全面审查报告（交付包外，随 zip 同级提供）

# v0.6 既有：
publisher/gateway/policy.py         # 账号级可见性策略、策略摘要、双重强制
publisher/gateway/approval_view.py  # 审批确认 challenge、逐字段 diff、纯文本渲染
publisher/gateway/verify.py         # 多强字段回查匹配、可见性状态机
tests/test_completion.py            # 18 个完善度测试

# v0.5 既有：
publisher/account/profile_check.py  # owner 文件、/proc 核对、只报告不删除
publisher/account/session.py        # owner 写入与优雅关闭顺序
publisher/adapters/spec_util.py     # 选择器版本化 + css_only 白名单
publisher/gateway/worker.py         # Heartbeat / 冷却 / 通知开关 / SIGTERM 优雅停机
publisher/db.py                     # 冷却列、backup API、脱敏审计导出
tests/test_ops_hardening.py         # 15 个运维加固测试

# v0.4 既有：
publisher/db.py                     # effects / approvals 表、列迁移、条件更新、reaper、requeue
publisher/approval.py               # 一次性哈希句柄、撤销、模式绑定
publisher/gateway/worker.py         # 租约/心跳/fencing、on_commit、UNKNOWN 收敛、通知
publisher/gateway/queue.py          # 原子入队、reconcile、证据、取消边界
publisher/adapters/*.py             # on_commit 提交钩子
publisher/adapters/bili_backends.py # probe_capabilities / require_capabilities
publisher/cli.py                    # 5 个运维命令 + resume 闭环
mcp_server.py                       # 11 工具
tests/test_reliability.py           # 22 个可靠性回归
```

## 完成度对照（研究报告 P0–P2 全部落地）

| 项 | 状态 |
| --- | --- |
| P0-1 双层账本 / P0-2 租约与 reaper / P0-3 令牌加固 / P0-4 账号串行 | ✅ v0.4 |
| P1-1 登录恢复 / P1-2 回查与证据 / P1-3 profile 自检 / P1-4 版本能力 / P1-5 MCP 外置 | ✅ v0.4–v0.6 |
| P2-1 选择器版本化 / P2-2 备份与演练 / P2-3 冷却窗口 / P2-4 审批差异与导出 | ✅ v0.5–v0.6 |

仍未做且**不建议做**的：多进程 worker 并行、通用 browser eval / shell 工具、绕过风控与验证码、同一账号混用 biliup 与开放平台双写、承诺恰好一次发布。

## 已知限制与上线前核对

- 队列语义是**至少一次执行**，不是恰好一次发布：知乎网页没有平台侧幂等键，靠审批、低频、默认草稿与提交前快照降低重复概率，无法从协议层消灭。
- 心跳用独立连接续租，`lease_seconds` 仍需按实际上传 P95 调；单进程单线程 worker 顺序执行，reaper 不会 reap 自己正在执行的任务。若未来做多进程 worker，心跳与 owner 文件需改成显式 fencing epoch。
- `biliup show` 输出格式随版本变化；`verify` 抓不到状态返回 `UNKNOWN` 并保留任务，需人工确认，不会误判成功。
- 开放平台投稿接口需 `ARC_BASE` 权限 + 签名 2.0；当前默认后端不走它，且同一账号不应混用 biliup 与开放平台双写。
- profile 自检只做报告与降级，不删除 `Singleton*`；确认 owner 与 Chromium 进程均已退出后由本地人工清理，再 `--clear` 解除降级。
- 沙盒内 pypi 不可达，`fastmcp` / `biliup` 未实装；本机 `uv sync` 与安装 biliup 后即可跑真实链路，契约测试用 `MockBackend` 覆盖全链路。
- 备份覆盖 SQLite 状态账本；profile 目录、cookie 文件与主密钥需另行本地加密备份（备份文件权限 0600）。
- `.data` 必须放在支持 SQLite 日志/文件锁的本机文件系统；NFS/SMB/virtiofs 等网络或虚拟挂载会出现 `disk I/O error`。`doctor` 的 `db_writable` 检查会做一次真实提交并清理探针表，能直接检出这类问题；`connect()` 的报错也会点名挂载类型。

## 边界与合规

- 不承诺「永不过期」；Cookie 过期、页面改版、风控都必然发生，目标是可观测、可恢复、单账号隔离。
- 不存账号密码、不让大模型持有凭证、不伪装设备指纹、不破解验证码。B站 cookie 内容由 biliup 管理，本网关只登记文件路径。
- 自动发布需遵守各平台用户协议；B站创作公约明确禁止「自动生成并由机器快速发布」与大批量投稿。默认姿态：低频、单账号串行、仅自己可见/草稿 + 人工确认。

## 平台注意

- 文件锁用 `fcntl`，面向 macOS / Linux；Windows 换 `msvcrt.locking`。
- SQLite 在不支持 WAL 的文件系统自动降级（DELETE → MEMORY），`doctor` 会提示。
- `fastmcp>=2,<3` 包用 `@mcp.tool`；切到 `mcp.server.fastmcp`（`mcp<2`）需改 `@mcp.tool()`。

## 相关项目

- [code2video](https://github.com/johboby/code2video) — 写清楚想要什么视频，自动安排镜头旁白字幕配乐并出片
- [llm-unit-economics-mvp](https://github.com/johboby/llm-unit-economics-mvp) — 把 token 单价、缓存与边际成本拆开算清楚
- [handoff-mvp](https://github.com/johboby/handoff-mvp) — 异常时刻的无损转人工编排层

## 联系与交流

- **公众号**：揽月界（企业介绍与产品动态）
- **邮箱**：samhoclub@163.com
- **微信**：cy321one
- **博客**：https://johboby.github.io/lanyuejie-blog/
- **问题反馈**：提交 [Issues](https://github.com/johboby/publisher-skeleton/issues)，或通过邮箱/微信联系
