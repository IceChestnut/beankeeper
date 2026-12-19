from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from beankeeper.config import load_all
from beankeeper.models import PostingDraft, TransactionDraft


@pytest.fixture
def ledger_root(tmp_path: Path) -> Path:
    source = Path(__file__).parent / "fixtures" / "sample_ledger"
    root = tmp_path / "ledger"
    shutil.copytree(source, root)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=root, check=True)
    return root


@pytest.fixture
def project(tmp_path: Path, ledger_root: Path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "members.yaml").write_text(
        """
default_currency: CNY
members:
  husband:
    display_name: "爸爸"
    default_asset_account: "Assets:Husband:WeChat"
    aliases:
      微信: "Assets:Husband:WeChat"
      支付宝: "Assets:Husband:Alipay"
      招行: "Liabilities:Husband:CMB"
    identities:
      - { platform: "cli_mock", client_id: "local", sender_id: "husband" }
      - { platform: "telegram", client_id: "tg_main", sender_id: "123456789" }
  wife:
    display_name: "妈妈"
    default_asset_account: "Assets:Wife:WeChat"
    aliases:
      微信: "Assets:Wife:WeChat"
      支付宝: "Assets:Wife:Alipay"
    identities:
      - { platform: "cli_mock", client_id: "local", sender_id: "wife" }
      - { platform: "wecom", client_id: "wecom_family", sender_id: "WangSi" }
""",
        encoding="utf-8",
    )
    (config_dir / "settings.yaml").write_text(
        f"""
app:
  data_dir: "../data"
  trace_dir: "../data/traces"
  sqlite_path: "../data/beankeeper.db"
  timezone: "Asia/Shanghai"
  members_file: "members.yaml"
ledger:
  root: "{ledger_root.as_posix()}"
  main_file: "main.bean"
  transactions_dir: "transactions"
  index_file: "transactions/index.bean"
  currency: "CNY"
  max_future_days: 1
  git:
    enabled: true
    auto_commit: true
    author_name: "Beankeeper Test"
    author_email: "beankeeper@test.local"
llm:
  base_url: "http://127.0.0.1:1/v1"
  api_key: "test-key"
  model: "mock"
  request_timeout: 1.0
budgets:
  record_max_repair_attempts: 1
  query_max_turns: 3
  query_max_tool_calls: 5
  query_max_tokens: 8000
  query_tool_timeout: 1.0
  query_deadline: 5.0
  max_rows: 20
dedup:
  window_minutes: 10
pending:
  ttl_minutes: 15
adapters: []
""",
        encoding="utf-8",
    )
    settings, members = load_all(config_dir / "settings.yaml")
    return settings, members, config_dir


def make_draft(
    *,
    amount: str = "18.50",
    account: str = "Expenses:Food:Coffee",
    payment: str = "Assets:Husband:WeChat",
    tx_date: date | None = None,
    payee: str = "瑞幸咖啡",
    narration: str = "生椰拿铁",
    status: str = "ready",
) -> TransactionDraft:
    if status != "ready":
        return TransactionDraft(
            status=status,
            missing_fields=["payment_account"] if status == "need_clarification" else [],
            clarification_question="用哪个账户付款？" if status == "need_clarification" else None,
        )
    value = Decimal(amount)
    return TransactionDraft(
        status="ready",
        tx_date=tx_date or date(2026, 12, 18),
        payee=payee,
        narration=narration,
        tags=["family"],
        postings=[
            PostingDraft(account=account, amount=value, currency="CNY"),
            PostingDraft(account=payment, amount=-value, currency="CNY"),
        ],
        evidence="test draft",
    )


def utc_now() -> datetime:
    return datetime.now(UTC)
