# Beankeeper SPEC

## 1. 目标

Beankeeper 是一个面向家庭的多客户端 Beancount 自动记账 Harness。它把来自
终端、Telegram、Slack、QQ、企业微信和微信 iLink 的自然语言消息或小票图片，
解析为受约束的交易草稿，经过确定性校验后写入一个真实可用的 Beancount
账本；同时支持受预算限制的只读查询、撤销、重复确认和可审计追踪。

核心原则：

1. 模型不能读写 `.bean` 文件，不能执行 Shell，也不能生成任意 BQL。
2. 金额、余额、汇总全程使用 `decimal.Decimal`；仅有适配器原始 HTTP 数值和
   LLM 采样温度使用浮点数。
3. 身份只由 `(platform, client_id, sender_id)` 精确决定，不根据昵称或文本猜。
4. 所有写入只经过一个账本服务入口：先校验、再落盘、再原生加载、最后提交 Git。
5. 任何模型失败、校验失败、Git 失败或原生 Beancount 失败都不能留下半笔记账。
6. 每条入站消息都留下轨迹；轨迹不保存原始图片、API Key 或完整隐私正文。

## 2. 目录与配置

```text
config/settings.example.yaml
config/members.example.yaml
prompts/record_system.md
prompts/query_system.md
src/beankeeper/
  config.py models.py main.py __main__.py
  ledger/      formatter validator git_ops service queries
  harness/     core router trace context llm_client record_flow query_loop
  state/       store
  adapters/    base cli_mock telegram slack qqbot wecom weixin_ilink media
scripts/
  report_metrics.py ledger_health_check.py
tests/
```

- `config/settings.yaml`、`config/members.yaml`、`data/`、`ledger/` 不入库；
  仓库只提供 `.example` 配置。
- 密钥通过 `${ENV_VAR}` 或 `${ENV_VAR:-default}` 注入；缺失变量展开为空字符串。
- 配置严格校验未知字段；`members.default_currency` 必须等于 `ledger.currency`。
- 账本是独立 Git 仓库，运行时数据目录由 `app` 段配置。

## 3. Phase 1：账本核心

### 3.1 交易草稿

- `TransactionDraft.status` 只允许 `ready`、`need_clarification`、
  `not_a_transaction`。
- 金额为非零 `Decimal`，只允许账本配置的单一币种，所有分录合计为零。
- 至少两条分录；账户必须处于打开且未关闭状态。
- 日期不能晚于配置允许的未来天数，也不能早于账本最早开户日期。
- `status=ready` 但日期缺失时，由账本服务补为当前日期。

### 3.2 校验

- 确定性规则检查账户、金额、币种、借贷、日期。
- 通过后在临时目录复制账本、加入候选交易，并用 Beancount 原生
  `loader.load_file` 复验；任何错误都拒绝写入。
- 月度文件 `transactions/YYYY-MM.bean` 追加交易；`transactions/index.bean`
  自动补充 `include`。
- 交易包含 `tx_id`、`member`、`source`、`recorded_at` 元数据与 `#family` 标签，
  可稳定地被查询、撤销和审计。

### 3.3 写入、提交、回滚

- 进程内 `asyncio.Lock` 与跨进程 `FileLock` 同时保护写入和撤销。
- 写入前备份月度文件与索引；Beancount 复验失败或 Git 提交失败时恢复原状并
  仅清理本次触碰的路径。
- Git 提交只包含本次触碰的路径，使用配置的作者和 `commit.gpgsign=false`。
- 写成功后记录内容指纹与 `tx_id` 的对应关系。

### 3.4 去重

- 指纹由日期、排序后的分录（账户、金额、币种）、成员、规范化后的商户名
  组成，忽略叙述、标签和证据。
- 同一成员 10 分钟内相同指纹视为重复，返回提示并保留待确认草稿。
- `/force` 跳过内容去重但保留全部校验。

### 3.5 撤销

- 只能撤销本人交易；`/undo` 选择本人在 24 小时内最近的一条。
- 移除完整交易块后再次用原生 Beancount 加载；失败则恢复。
- 撤销提交一条恢复提交，并删除对应内容指纹，使同一交易可重新记录。

### 3.6 只读查询

模型只能使用三个只读函数：

- `search_recent_transactions(keyword, member_id?, limit)`
- `get_monthly_expense_summary(year, month, member_id?)`
- `get_account_balances(account_prefix)`

结果最多返回 20 行；账本无法原生加载时返回错误而不是部分结果。

## 4. Phase 2：Harness

### 4.1 消息处理

- 入站模型为 `InboundEvent`：平台、客户端实例、平台消息 ID、会话、发送者、
  文本、可选图片字节、回复上下文、接收时间。
- 先用 SQLite 主键 claim `(platform, client_id, platform_msg_id)`；重复回调直接
  返回空，不调用 LLM、不重复回复。
- 未绑定身份只返回绑定提示并记录 `unbound` 轨迹。

### 4.2 确定性路由

- `/month [YYYY-MM]`、`/balance`、`/undo`、`/cancel`、`/force`、`/help`、
  `/start` 零 LLM 调用。
- 带问号或包含“多少、几笔、统计、汇总、查询、账单、花销、支出、余额、对比、
  上月/本月/今年/去年”等关键词走查询；其余走记账。
- `/cancel` 清除当前成员待补全草稿；`/force` 记录最近一次被内容去重拦截的草稿。

### 4.3 记账流程

- 上下文由确定性代码组装：当前日期、成员、默认付款账户、别名、可用科目、
  最近相似历史、待补全草稿；模型使用结构化输出返回 `TransactionDraft`。
- 支持小票图片的多模态输入，但模型只接受适配器处理后的图片字节。
- `need_clarification` 保存草稿并只问一个问题；下一轮输入携带旧草稿合并。
- 校验失败最多进行一次确定性修复重试，附上确切校验问题。
- 内容重复保存为 `force` 待确认；成功、取消或到期后清理草稿。
- 记账流不向模型暴露任何工具。

### 4.4 查询流程

- 只提供上述三个只读工具；工具调用有参数白名单和超时。
- 达到 `query_max_turns`、工具次数、Token 预算或总时限时，移除工具并做最终
  回答；明确标注未覆盖的查询范围。
- 最终回答不再执行任何工具；工具错误转为结果中的错误对象，不抛出到模型之外。

### 4.5 可观测性与状态

- 每条消息输出一行 JSONL（只追加），字段包括 `trace_id`、时间、平台、成员、
  路由、状态、`llm_called`、轮次、Token、工具次数、校验次数、延迟、`tx_id`、
  错误码、`image_present`、`image_size`、截断后的文本预览。
- 轨迹不包含原始图片字节或 `data:image`。
- SQLite 三张表：`processed_messages`、`tx_dedup`、`pending_drafts`。

## 5. Phase 3：多平台适配器

- `BaseChannelAdapter` 定义 `start(on_event)`、`stop()`、`send(msg)`。
- `AdapterPool` 按 `(platform, client_id)` 精确注册、启动、停止和回发；禁止同一
  key 重复注册。
- 所有适配器必须把平台发送者与适配器实例身份原样传给 Harness，由成员表解析；
  两个不同平台发送同一句话时按各自成员和付款账户分别记录。
- 同一平台消息重放只由 Harness 记录一次。

适配器：

- `cli_mock`：`/as <member>` 切换身份，`/img <path>` 缓存图片，随后输入说明；
  `/quit` 退出；业务命令转交 Harness。
- `telegram`：Bot API 长轮询；取最大尺寸照片，经 `getFile` 下载并压缩；
  回复带 `reply_to_message_id`；仅依赖 `httpx`。
- `slack`：Socket Mode；允许文本与 `file_share` 图片消息；下载需 Bot Token
  鉴权的私有文件；回复在线程内；`slack-sdk` 为可选依赖。
- `qqbot`：参考 Hermes Agent 官方 `qqbot` 插件的 QQ Bot API v2 协议。用
  App ID / Client Secret 换取 access token，经 `/gateway` 建立 WebSocket，
  支持 Hello/Identify/Resume、心跳 ACK 检测、重连退避与关闭码处理；入站支持
  C2C、群 @ 消息、频道消息与频道私信，发送者以平台 OpenID 精确映射成员。
  回复走 REST（文本或 markdown），支持 4000 字分片；小票图片附件在 URL
  公网安全检查后下载、压缩并作为多模态输入，失败时明确拒绝。语音转写、
  交互按钮和主动发送媒体不在该适配器范围内。
- `wecom`：企业微信 AES-CBC 加密回调，SHA1 签名验证、AES 解密/加密、XML
  解析、图片临时素材下载、access token 缓存与主动文本发送；GET 验证与 POST
  回调路径独立；非法签名返回 403。
- `weixin_ilink`：可配置基址、token、轮询与发送路径；解析文本/图片消息与回复
  上下文；客户端实例可多开。
- 通用图片处理：Pillow 校验图片；超过大小限制时按多档尺寸和 JPEG 质量压缩；
  无法下载、解析或压到限制内时明确回复拒绝，不把坏图片交给模型。

## 6. Phase 4：运维

### 6.1 `scripts/report_metrics.py`

读取轨迹 JSONL，忽略空行和坏行，输出：

- 总消息数、LLM 介入消息数、介入率 `R_LLM`
- 平均延迟（毫秒）、总 Token
- 校验首次通过率（`validation_attempts == 1` 且成功记账）
- 失败原因分布、路由分布、成员分布
- 支持 `--trace-dir`、`--since`（ISO-8601）和 `--json`

### 6.2 `scripts/ledger_health_check.py`

- 用 Beancount 原生加载器执行完整 `bean-check`，有错误时退出码为 1。
- 统计 `Expenses:Uncategorized*` 分录并列出最近记录。
- 根据最近交易活动或可选的 `data/reconciliations.json` 中的人工对账日期，
  列出超过阈值未对账且余额非零的资产/负债账户。
- 支持 `--config`、`--members`、`--stale-days`、`--json` 和纯文本摘要。

## 7. 依赖与入口

- Python `>=3.11`，uv 管理依赖；核心依赖：beancount、beanquery、pydantic、
  PyYAML、openai、fastapi、uvicorn、httpx、websockets、filelock、Pillow、cryptography。
- 可选依赖：`slack-sdk`（`--extra slack`）。
- 入口：`python -m beankeeper` / `beankeeper`。
- `--mode all|cli_mock|serve`；`--config`、`--members` 可覆盖默认路径。
- 安装包内附带 `beankeeper/prompts/*.md`；源码运行时回退到仓库根 `prompts/`。

## 8. 验收

```powershell
uv sync --extra dev
uv run pytest -q
uvx ruff check src scripts tests
uv run bean-check tests/fixtures/sample_ledger/main.bean
uv run python -m beankeeper --help
```

验收必须覆盖：

- 正常记账、月度文件与索引、Git 提交
- 未知账户/金额不平衡/未来日期拒绝且零副作用
- 原生 Beancount 复验失败与 Git 提交失败回滚
- 10 分钟内容去重、`/force`、24 小时撤销与跨成员撤销禁止
- 平台消息 ID 幂等、未绑定身份拒绝
- 零 LLM 快速指令、字段澄清、一次修复重试、多模态图片
- 查询预算耗尽时最后一轮无工具，Token/时限限制生效
- 多平台同文本分别记账、适配器精确回发
- QQ 网关握手/恢复/心跳与 C2C/群/频道事件解析、文本回复、图片压缩/拒绝
- 企业微信加密回调往返、图片压缩/拒绝
- 运营脚本在正常、坏数据和空数据上可运行
