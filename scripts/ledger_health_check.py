"""Offline ledger health summary.

Runs the native Beancount loader (the same check as ``bean-check``), counts
uncategorized postings, and reports asset/liability accounts that have not been
reconciled recently. Reconciliation dates can be supplied in
``data/reconciliations.json`` as ``{"Assets:Husband:WeChat": "2026-12-01"}``.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from beancount import loader
from beancount.core import data

from beankeeper.config import load_all


def check_ledger(settings, members, *, stale_days: int = 30) -> dict[str, Any]:
    entries, errors, _ = loader.load_file(str(settings.ledger.main_path))
    transactions = [entry for entry in entries if isinstance(entry, data.Transaction)]
    uncategorized = []
    last_activity: dict[str, date] = {}
    balances: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
    for transaction in transactions:
        for posting in transaction.postings:
            if posting.account.startswith("Expenses:Uncategorized"):
                uncategorized.append(
                    {
                        "tx_id": transaction.meta.get("tx_id", ""),
                        "date": transaction.date.isoformat(),
                        "payee": transaction.payee or "",
                        "narration": transaction.narration or "",
                    }
                )
            if posting.units is not None:
                balances[(posting.account, posting.units.currency)] += posting.units.number
            if posting.account.startswith(("Assets:", "Liabilities:")):
                current = last_activity.get(posting.account)
                if current is None or transaction.date > current:
                    last_activity[posting.account] = transaction.date

    reconciliation_path = settings.app.data_dir / "reconciliations.json"
    reconciled: dict[str, str] = {}
    if reconciliation_path.exists():
        try:
            reconciled = json.loads(reconciliation_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            reconciled = {}

    today = date.today()
    stale_accounts = []
    for (account, currency), balance in balances.items():
        if not account.startswith(("Assets:", "Liabilities:")):
            continue
        if balance == 0:
            continue
        raw = reconciled.get(account)
        try:
            last = date.fromisoformat(raw) if raw else last_activity.get(account)
        except (TypeError, ValueError):
            last = last_activity.get(account)
        if last is None or (today - last).days > stale_days:
            stale_accounts.append(
                {
                    "account": account,
                    "currency": currency,
                    "balance": f"{balance:f}",
                    "last_reconciled": last.isoformat() if last else None,
                    "days_since": (today - last).days if last else None,
                }
            )
    stale_accounts.sort(key=lambda item: item["days_since"] or 99999, reverse=True)
    return {
        "main_file": str(settings.ledger.main_path),
        "bean_check_ok": not errors,
        "errors": [str(getattr(error, "message", error)) for error in errors[:10]],
        "transaction_count": len(transactions),
        "uncategorized_count": len(uncategorized),
        "uncategorized": uncategorized[:20],
        "stale_account_count": len(stale_accounts),
        "stale_accounts": stale_accounts[:20],
        "members": len(members.members),
    }


def render(summary: dict[str, Any]) -> str:
    lines = [
        "Beankeeper ledger health",
        f"账本: {summary['main_file']}",
        f"bean-check: {'OK' if summary['bean_check_ok'] else 'FAILED'}",
        f"交易笔数: {summary['transaction_count']}",
        f"未分类笔数: {summary['uncategorized_count']}",
    ]
    if summary["errors"]:
        lines.append("错误:")
        lines.extend(f"- {error}" for error in summary["errors"])
    if summary["uncategorized"]:
        lines.append("未分类记录:")
        for row in summary["uncategorized"]:
            lines.append(
                f"- {row['date']} {row['payee']} {row['narration']} ({row['tx_id']})"
            )
    lines.append(f"长期未对账账户: {summary['stale_account_count']}")
    for row in summary["stale_accounts"]:
        lines.append(
            f"- {row['account']}: {row['balance']} {row['currency']}，"
            f"最近对账 {row['last_reconciled'] or '从未'}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Beankeeper ledger health check")
    parser.add_argument("--config", default="config/settings.yaml")
    parser.add_argument("--members", default=None)
    parser.add_argument("--stale-days", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    settings, members = load_all(args.config, args.members)
    summary = check_ledger(settings, members, stale_days=args.stale_days)
    print(json.dumps(summary, ensure_ascii=False, indent=2) if args.json else render(summary))
    return 0 if summary["bean_check_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
