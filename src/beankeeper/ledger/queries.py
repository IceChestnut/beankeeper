"""The only read-only query surface exposed to the model."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from beancount import loader
from beancount.core import data

from beankeeper.config import LedgerConfig


class QueryError(RuntimeError):
    pass


class LedgerQueries:
    def __init__(self, config: LedgerConfig, max_rows: int = 20):
        self.config = config
        self.max_rows = max(1, min(max_rows, 20))

    def _load(self) -> list:
        entries, errors, _ = loader.load_file(str(self.config.main_path))
        if errors:
            raise QueryError(
                "ledger does not load cleanly: "
                + "; ".join(str(getattr(error, "message", error)) for error in errors[:3])
            )
        return list(entries)

    def _transactions(self) -> list:
        return [entry for entry in self._load() if isinstance(entry, data.Transaction)]

    def _limit(self, limit: int) -> int:
        return max(1, min(int(limit), self.max_rows))

    def _postings(self, transaction: data.Transaction) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        for posting in transaction.postings:
            if posting.units is None:
                continue
            result.append(
                {
                    "account": posting.account,
                    "amount": f"{posting.units.number:f}",
                    "currency": posting.units.currency,
                }
            )
        return result

    def search_recent_transactions(
        self,
        keyword: str,
        member_id: str | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        needle = (keyword or "").strip().casefold()
        rows: list[dict[str, Any]] = []
        for transaction in sorted(
            self._transactions(),
            key=lambda item: (item.date, str(item.meta.get("recorded_at") or "")),
            reverse=True,
        ):
            if member_id and transaction.meta.get("member") != member_id:
                continue
            haystack = " ".join(
                [
                    transaction.payee or "",
                    transaction.narration or "",
                    " ".join(sorted(transaction.tags or [])),
                    " ".join(posting.account for posting in transaction.postings),
                ]
            ).casefold()
            if needle and needle not in haystack:
                continue
            rows.append(
                {
                    "date": transaction.date.isoformat(),
                    "payee": transaction.payee or "",
                    "narration": transaction.narration or "",
                    "tx_id": transaction.meta.get("tx_id", ""),
                    "member": transaction.meta.get("member", ""),
                    "postings": self._postings(transaction),
                }
            )
            if len(rows) >= self._limit(limit):
                break
        return rows

    def get_monthly_expense_summary(
        self,
        year: int,
        month: int,
        member_id: str | None = None,
    ) -> dict[str, Any]:
        if not 1 <= month <= 12:
            raise ValueError("month must be between 1 and 12")
        total = Decimal(0)
        by_account: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
        count = 0
        currency = self.config.currency
        for transaction in self._transactions():
            if transaction.date.year != year or transaction.date.month != month:
                continue
            if member_id and transaction.meta.get("member") != member_id:
                continue
            matched = False
            for posting in transaction.postings:
                if posting.units is None or not posting.account.startswith("Expenses:"):
                    continue
                amount = posting.units.number
                total += amount
                by_account[posting.account] += amount
                currency = posting.units.currency
                matched = True
            if matched:
                count += 1
        ranked = sorted(by_account.items(), key=lambda item: abs(item[1]), reverse=True)
        return {
            "period": f"{year:04d}-{month:02d}",
            "member_id": member_id,
            "currency": currency,
            "total_expense": f"{total:f}",
            "transaction_count": count,
            "by_account": [
                {"account": account, "amount": f"{amount:f}"}
                for account, amount in ranked[: self.max_rows]
            ],
            "truncated": len(ranked) > self.max_rows,
        }

    def get_account_balances(self, account_prefix: str = "Assets:") -> list[dict[str, Any]]:
        balances: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
        for transaction in self._transactions():
            for posting in transaction.postings:
                if posting.units is None or not posting.account.startswith(account_prefix):
                    continue
                balances[(posting.account, posting.units.currency)] += posting.units.number
        rows = [
            {"account": account, "balance": f"{balance:f}", "currency": currency}
            for (account, currency), balance in balances.items()
        ]
        rows.sort(key=lambda item: abs(Decimal(item["balance"])), reverse=True)
        return rows[: self.max_rows]

    def open_accounts(self) -> list[str]:
        entries = self._load()
        closed = {entry.account for entry in entries if isinstance(entry, data.Close)}
        return sorted(
            entry.account
            for entry in entries
            if isinstance(entry, data.Open) and entry.account not in closed
        )

    def earliest_open_date(self) -> date | None:
        dates = [entry.date for entry in self._load() if isinstance(entry, data.Open)]
        return min(dates) if dates else None

    def account_exists(self, account: str) -> bool:
        return account in set(self.open_accounts())
