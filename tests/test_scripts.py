from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.ledger_health_check import check_ledger
from scripts.ledger_health_check import render as render_health
from scripts.report_metrics import compute_metrics, load_records, render

from .conftest import make_draft


def test_trace_metrics_are_computed(tmp_path: Path):
    trace = tmp_path / "traces"
    trace.mkdir()
    rows = [
        {
            "timestamp": datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
            "route": "record",
            "status": "recorded",
            "llm_called": True,
            "llm_tokens": 100,
            "latency_ms": 200,
            "validation_attempts": 1,
            "member_id": "husband",
        },
        {
            "timestamp": datetime(2026, 12, 2, tzinfo=UTC).isoformat(),
            "route": "command:month",
            "status": "ok",
            "llm_called": False,
            "llm_tokens": 0,
            "latency_ms": 10,
            "validation_attempts": 0,
            "member_id": "wife",
        },
        {
            "timestamp": datetime(2026, 12, 3, tzinfo=UTC).isoformat(),
            "route": "record",
            "status": "invalid",
            "llm_called": True,
            "llm_tokens": 50,
            "latency_ms": 300,
            "validation_attempts": 2,
            "error_code": "validation_failed",
            "member_id": "husband",
        },
    ]
    (trace / "2026-12.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    records = load_records(trace)
    metrics = compute_metrics(records)
    assert metrics["total_messages"] == 3
    assert metrics["llm_intervention_rate"] == pytest.approx(0.6667)
    assert metrics["total_tokens"] == 150
    assert metrics["validation_first_pass_rate"] == 0.5
    assert metrics["failure_reasons"] == {"validation_failed": 1}
    assert "R_LLM" in render(metrics)


@pytest.mark.asyncio
async def test_ledger_health_reports_uncategorized(project):
    from beankeeper.ledger.service import LedgerService

    settings, members, _ = project
    service = LedgerService(settings.ledger, members)
    result = await service.record_transaction(
        make_draft(account="Expenses:Uncategorized", payee="未知商户"),
        member_id="husband",
        source="test",
    )
    assert result.status == "recorded"
    summary = check_ledger(settings, members, stale_days=1)
    assert summary["bean_check_ok"] is True
    assert summary["transaction_count"] == 1
    assert summary["uncategorized_count"] == 1
    assert "未分类笔数: 1" in render_health(summary)

