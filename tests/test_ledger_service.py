from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal

import pytest

from beankeeper.ledger.service import LedgerService
from beankeeper.state.store import StateStore

from .conftest import make_draft


def make_service(project, *, with_store: bool = True) -> tuple[LedgerService, StateStore | None]:
    settings, members, _ = project
    store = StateStore(settings.app.sqlite_path) if with_store else None
    service = LedgerService(
        settings.ledger,
        members,
        store=store,
        dedup_window_minutes=settings.dedup.window_minutes,
    )
    return service, store


@pytest.mark.asyncio
async def test_valid_transaction_is_formatted_written_indexed_and_committed(project):
    service, store = make_service(project)
    result = await service.record_transaction(
        make_draft(),
        member_id="husband",
        source="cli_mock:local",
    )
    assert result.status == "recorded", result
    assert result.tx_id
    settings, _, _ = project
    month = settings.ledger.month_path(2026, 12)
    text = month.read_text(encoding="utf-8")
    assert result.tx_id in text
    assert "Expenses:Food:Coffee" in text
    assert "18.50 CNY" in text
    assert 'include "2026-12.bean"' in settings.ledger.index_path.read_text(encoding="utf-8")
    assert service.git.head()
    log = service.git._run("log", "--oneline", "-1").stdout
    assert "ledger: record" in log
    assert store is not None
    store.close()


@pytest.mark.asyncio
async def test_invalid_account_balance_and_future_date_are_rejected_cleanly(project):
    service, store = make_service(project)
    settings, _, _ = project
    before = settings.ledger.index_path.read_text(encoding="utf-8")
    head_before = service.git.head()

    bad_account = await service.record_transaction(
        make_draft(account="Expenses:DoesNotExist"),
        member_id="husband",
        source="cli_mock:local",
    )
    assert bad_account.status == "invalid"
    assert any(issue.code == "unknown_account" for issue in bad_account.issues)

    unbalanced = make_draft()
    unbalanced.postings[1].amount = Decimal("-1.00")
    bad_balance = await service.record_transaction(
        unbalanced,
        member_id="husband",
        source="cli_mock:local",
    )
    assert bad_balance.status == "invalid"
    assert any(issue.code == "unbalanced" for issue in bad_balance.issues)

    future = await service.record_transaction(
        make_draft(tx_date=date(2099, 1, 1)),
        member_id="husband",
        source="cli_mock:local",
    )
    assert future.status == "invalid"
    assert any(issue.code == "future_date" for issue in future.issues)

    assert settings.ledger.index_path.read_text(encoding="utf-8") == before
    assert service.git.head() == head_before
    assert not list(settings.ledger.transactions_path.glob("2099-*.bean"))
    if store:
        store.close()


@pytest.mark.asyncio
async def test_platform_message_idempotency_and_content_dedup(project):
    service, store = make_service(project)
    assert store is not None
    assert store.claim_message("cli_mock", "local", "msg-1") is True
    assert store.claim_message("cli_mock", "local", "msg-1") is False
    assert store.claim_message("cli_mock", "local", "msg-2") is True

    first = await service.record_transaction(
        make_draft(),
        member_id="husband",
        source="cli_mock:local",
    )
    assert first.status == "recorded"
    duplicate = await service.record_transaction(
        make_draft(narration="另一条描述"),
        member_id="husband",
        source="cli_mock:local",
    )
    assert duplicate.status == "duplicate"
    forced = await service.record_transaction(
        make_draft(narration="确认再记"),
        member_id="husband",
        source="cli_mock:local",
        force=True,
    )
    assert forced.status == "recorded"
    assert forced.tx_id != first.tx_id
    store.close()


@pytest.mark.asyncio
async def test_ten_concurrent_transactions_do_not_interleave(project):
    service, store = make_service(project)
    drafts = [
        make_draft(
            amount=f"{10 + index}.00",
            payee=f"商户{index}",
            narration=f"并发{index}",
            tx_date=date(2026, 12, 18),
        )
        for index in range(10)
    ]
    results = await asyncio.gather(
        *[
            service.record_transaction(
                draft,
                member_id="husband",
                source="cli_mock:local",
            )
            for draft in drafts
        ]
    )
    assert all(result.status == "recorded" for result in results), results
    settings, _, _ = project
    text = settings.ledger.month_path(2026, 12).read_text(encoding="utf-8")
    assert text.count("tx_id:") == 10
    _, errors, _ = __import__("beancount.loader", fromlist=["load_file"]).load_file(
        str(settings.ledger.main_path)
    )
    assert errors == []
    log = service.git._run("log", "--oneline").stdout
    assert log.count("ledger: record") == 10
    if store:
        store.close()


@pytest.mark.asyncio
async def test_undo_only_removes_own_last_transaction(project):
    service, store = make_service(project)
    husband = await service.record_transaction(
        make_draft(amount="11.00", payee="丈夫商户"),
        member_id="husband",
        source="cli_mock:local",
    )
    wife = await service.record_transaction(
        make_draft(
            amount="22.00",
            payee="妻子商户",
            payment="Assets:Wife:WeChat",
        ),
        member_id="wife",
        source="cli_mock:local",
    )
    assert husband.status == wife.status == "recorded"

    forbidden = await service.undo(husband.tx_id, "wife")
    assert forbidden.status == "forbidden"
    still_there = await service.undo_last("husband")
    assert still_there.status == "undone"
    assert still_there.tx_id == husband.tx_id
    settings, _, _ = project
    text = settings.ledger.month_path(2026, 12).read_text(encoding="utf-8")
    assert husband.tx_id not in text
    assert wife.tx_id in text
    _, errors, _ = __import__("beancount.loader", fromlist=["load_file"]).load_file(
        str(settings.ledger.main_path)
    )
    assert errors == []
    if store:
        store.close()


@pytest.mark.asyncio
async def test_git_failure_rolls_back_worktree(project):
    service, store = make_service(project)
    settings, _, _ = project
    # Make the ledger repository reject commits without touching unrelated files.
    hook = settings.ledger.root / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    before = settings.ledger.index_path.read_text(encoding="utf-8")
    result = await service.record_transaction(
        make_draft(payee="会失败的商户"),
        member_id="husband",
        source="cli_mock:local",
    )
    assert result.status == "error"
    assert settings.ledger.index_path.read_text(encoding="utf-8") == before
    assert not settings.ledger.month_path(2026, 12).exists()
    status = service.git._run("status", "--porcelain").stdout.strip()
    assert status == ""
    if store:
        store.close()

