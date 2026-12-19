"""Deterministic validation before anything reaches the ledger file."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from beancount import loader
from beancount.core import data

from beankeeper.config import LedgerConfig
from beankeeper.models import TransactionDraft, ValidationIssue


@dataclass(frozen=True)
class LedgerSnapshot:
    entries: list
    errors: list
    options: dict
    open_accounts: set[str]
    closed_accounts: set[str]
    earliest_open_date: date | None
    tx_ids: set[str]

    @property
    def usable_accounts(self) -> set[str]:
        return self.open_accounts - self.closed_accounts


class LedgerValidator:
    def __init__(self, config: LedgerConfig):
        self.config = config

    def load_snapshot(self, main_path: Path | None = None) -> LedgerSnapshot:
        path = main_path or self.config.main_path
        entries, errors, options = loader.load_file(str(path))
        open_accounts: set[str] = set()
        closed_accounts: set[str] = set()
        earliest: date | None = None
        tx_ids: set[str] = set()
        for entry in entries:
            if isinstance(entry, data.Open):
                open_accounts.add(entry.account)
                if earliest is None or entry.date < earliest:
                    earliest = entry.date
            elif isinstance(entry, data.Close):
                closed_accounts.add(entry.account)
            elif isinstance(entry, data.Transaction):
                tx_id = entry.meta.get("tx_id")
                if tx_id:
                    tx_ids.add(str(tx_id))
        return LedgerSnapshot(
            entries=list(entries),
            errors=list(errors),
            options=options,
            open_accounts=open_accounts,
            closed_accounts=closed_accounts,
            earliest_open_date=earliest,
            tx_ids=tx_ids,
        )

    def validate_draft(
        self,
        draft: TransactionDraft,
        *,
        today: date | None = None,
        snapshot: LedgerSnapshot | None = None,
        native_check: bool = True,
    ) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []
        today = today or date.today()

        if draft.status != "ready":
            return [ValidationIssue(code="not_ready", message=f"draft status is {draft.status!r}")]
        if draft.tx_date is None:
            issues.append(ValidationIssue(code="missing_date", message="tx_date is required"))
        if len(draft.postings) < 2:
            issues.append(
                ValidationIssue(code="too_few_postings", message="a transaction needs at least 2 postings")
            )

        snapshot = snapshot or self.load_snapshot()
        if snapshot.errors:
            issues.append(
                ValidationIssue(
                    code="ledger_load_error",
                    message="the existing ledger does not load cleanly: "
                    + "; ".join(str(getattr(error, "message", error)) for error in snapshot.errors[:3]),
                )
            )

        usable = snapshot.usable_accounts
        for index, posting in enumerate(draft.postings):
            if not posting.account or posting.account not in usable:
                issues.append(
                    ValidationIssue(
                        code="unknown_account",
                        message=f"account {posting.account!r} is not open",
                        account=posting.account,
                        posting_index=index,
                    )
                )
            if not posting.amount.is_finite():
                issues.append(
                    ValidationIssue(
                        code="invalid_amount",
                        message="amount must be finite",
                        account=posting.account,
                        posting_index=index,
                    )
                )
            elif posting.amount == 0:
                issues.append(
                    ValidationIssue(
                        code="zero_amount",
                        message="amount must not be zero",
                        account=posting.account,
                        posting_index=index,
                    )
                )

        currencies = {posting.currency.upper() for posting in draft.postings}
        if len(currencies) != 1:
            issues.append(
                ValidationIssue(
                    code="multi_currency",
                    message=f"exactly one currency is supported per transaction, got {sorted(currencies)}",
                )
            )
        else:
            currency = next(iter(currencies))
            if currency != self.config.currency.upper():
                issues.append(
                    ValidationIssue(
                        code="unsupported_currency",
                        message=f"currency {currency!r} is not the ledger currency {self.config.currency!r}",
                    )
                )
            total = sum((posting.amount for posting in draft.postings), Decimal(0))
            if total != 0:
                issues.append(
                    ValidationIssue(
                        code="unbalanced",
                        message=f"postings must sum to 0 {currency}, got {total:f}",
                    )
                )

        if draft.tx_date is not None:
            latest = today + timedelta(days=self.config.max_future_days)
            if draft.tx_date > latest:
                issues.append(
                    ValidationIssue(
                        code="future_date",
                        message=f"tx_date {draft.tx_date} is later than allowed {latest}",
                    )
                )
            if snapshot.earliest_open_date and draft.tx_date < snapshot.earliest_open_date:
                issues.append(
                    ValidationIssue(
                        code="date_before_ledger",
                        message=f"tx_date {draft.tx_date} is before the earliest account open date "
                        f"{snapshot.earliest_open_date}",
                    )
                )

        if not issues and native_check and draft.tx_date is not None:
            issues.extend(self._native_check(draft))
        return issues

    def _native_check(self, draft: TransactionDraft) -> list[ValidationIssue]:
        from .formatter import format_transaction, new_tx_id

        assert draft.tx_date is not None
        block = format_transaction(
            draft,
            member_id="__validation__",
            source="__validation__",
            tx_id=new_tx_id(draft.tx_date),
            recorded_at=datetime.now(),
        )
        with tempfile.TemporaryDirectory(prefix="beankeeper-validate-") as tmp:
            temp_root = Path(tmp) / "ledger"
            shutil.copytree(
                self.config.root,
                temp_root,
                ignore=shutil.ignore_patterns(".git", ".beankeeper.lock", "__pycache__"),
            )
            month = temp_root / self.config.transactions_dir / f"{draft.tx_date:%Y-%m}.bean"
            month.parent.mkdir(parents=True, exist_ok=True)
            index = temp_root / self.config.index_file
            index.parent.mkdir(parents=True, exist_ok=True)
            index_text = index.read_text(encoding="utf-8") if index.exists() else ""
            include = f'include "{month.name}"'
            if include not in index_text:
                index_text = index_text.rstrip() + "\n" + include + "\n"
                index.write_text(index_text, encoding="utf-8")
            if month.exists():
                existing = month.read_text(encoding="utf-8")
            else:
                existing = ""
            separator = "" if not existing or existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
            month.write_text(existing + separator + block, encoding="utf-8")
            _, errors, _ = loader.load_file(str(temp_root / self.config.main_file))
            return [
                ValidationIssue(
                    code="beancount_error",
                    message=str(getattr(error, "message", error)),
                )
                for error in errors
            ]

    @staticmethod
    def format_issues(issues: list[ValidationIssue]) -> str:
        return "\n".join(f"- {issue.code}: {issue.message}" for issue in issues)
