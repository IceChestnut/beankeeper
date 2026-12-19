# Beankeeper

The implementation contract and acceptance checklist are in [SPEC.md](SPEC.md).

Beankeeper is a small, deterministic-first family bookkeeping harness on top of
[Beancount](https://beancount.github.io/). Chat messages from several clients
(CLI, Telegram, Slack, QQ Bot, WeCom, WeChat iLink) are mapped to a family member by a
configured identity table, parsed by an LLM into a bounded `TransactionDraft`,
and written to the ledger only through a process-local, validated service.

The important safety properties are:

- the model never receives shell access and never reads or writes `.bean` files;
- all amounts use `decimal.Decimal`, never `float`;
- identity is resolved from `(platform, client_id, sender_id)`, never guessed;
- a write passes account/balance/date/Beancount native validation, is appended
  to a monthly file, and is committed to git;
- every inbound message produces one append-only JSONL trace.

## Quick start

```powershell
uv sync --extra dev
Copy-Item config/settings.example.yaml config/settings.yaml
Copy-Item config/members.example.yaml config/members.yaml
# edit the two files, then:
uv run python -m beankeeper --mode cli_mock
```

In the CLI mock:

```text
/as husband
微信花了 20 买水果
/month
/balance
/undo
/as wife
午饭 35 支付宝
/quit
```

Use `/img C:\path\to\receipt.jpg` followed by a caption to send a receipt image.

## Tests

```powershell
uv run pytest -q
```

The test suite uses an isolated ledger fixture and a mock LLM; it never needs a
network connection or a real API key.

## Runtime layout

`config/settings.example.yaml` documents every option. Runtime state (SQLite,
traces) lives under `data/`; the real ledger lives under `ledger/`. Both are
ignored by git in this repository, while the ledger itself is a separate git
repository initialized by the operator.

## Channels

- `cli_mock`: local multi-member terminal simulator, no network required.
- `telegram`: Bot API long polling; configure `token` and a `(platform, client_id, sender_id)` identity.
- `wecom`: encrypted callback server implemented with FastAPI; set the callback URL, token, AES key and corp id.
- `weixin_ilink`: configurable iLink HTTP polling contract (`base_url`, `token`, paths and field aliases).
- `slack`: Socket Mode adapter; install the optional extra with `uv sync --extra slack` and provide `app_token` / `bot_token`.
- `qqbot`: official QQ Bot API v2 adapter, following the protocol of Hermes Agent's official `qqbot` plugin. Set `QQ_APP_ID` and `QQ_CLIENT_SECRET`, register at [q.qq.com](https://q.qq.com), and enable the C2C / group @-mention / guild intents your bot needs. Inbound C2C, group @-message, guild channel and guild DM events are received over the QQ WebSocket gateway (Hello/Identify or Resume, heartbeat, reconnect); replies use the REST API with markdown or plain text. Receipt images are downloaded from QQ attachments with URL safety checks, compressed to `max_image_bytes`, and passed to the model as a multimodal receipt; failed/oversized image-only messages get a clear rejection. QQ sender IDs are platform **OpenIDs**, not QQ numbers, so put the OpenID in the matching `members.yaml` identity entry. This adapter focuses on text and receipt images; voice transcription, inline keyboards and outbound media are not included. A bot in sandbox mode only receives messages from its configured test channel, and group chats require an @-mention of the bot.

Outbound replies always go back through the exact `(platform, client_id)` adapter
that received the message.  Platform message IDs are claimed in SQLite before
any LLM call, so a replayed webhook or polled message never records twice.

## Operations

```powershell
# Trace metrics: LLM intervention rate, latency, tokens, first-pass validation, failures
uv run python scripts/report_metrics.py --trace-dir data/traces
uv run python scripts/report_metrics.py --trace-dir data/traces --json

# Ledger health: full Beancount load, uncategorized postings, stale unreconciled accounts
uv run python scripts/ledger_health_check.py --config config/settings.yaml
```

Reconciliation dates are optional and live in `data/reconciliations.json`:
`{"Assets:Husband:WeChat": "2026-12-01"}`. Without an entry, the last ledger
activity for that asset/liability account is used as a conservative fallback.
