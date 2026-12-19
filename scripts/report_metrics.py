"""Offline metrics from append-only JSONL traces.

Example:
    uv run python scripts/report_metrics.py --trace-dir data/traces
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any


def load_records(trace_dir: str | Path, since: datetime | None = None) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted(Path(trace_dir).glob("*.jsonl")):
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict):
                        continue
                    timestamp = datetime.fromisoformat(record["timestamp"])
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue
                if since is not None:
                    if timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=UTC)
                    if timestamp < since:
                        continue
                records.append(record)
    return records


def compute_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    llm_records = [record for record in records if record.get("llm_called")]
    latencies = [int(record.get("latency_ms") or 0) for record in records]
    tokens = sum(int(record.get("llm_tokens") or 0) for record in records)
    validation_records = [
        record for record in records if int(record.get("validation_attempts", 0)) > 0
    ]
    first_pass = [
        record
        for record in validation_records
        if int(record.get("validation_attempts", 0)) == 1
        and record.get("status") == "recorded"
    ]
    failures = Counter(
        str(record.get("error_code") or record.get("status"))
        for record in records
        if record.get("status") not in {"recorded", "ok", "not_a_transaction", "need_clarification"}
        and record.get("error_code")
    )
    routes = Counter(str(record.get("route", "unknown")) for record in records)
    members = Counter(str(record.get("member_id") or "unbound") for record in records)
    return {
        "total_messages": total,
        "llm_messages": len(llm_records),
        "llm_intervention_rate": round(len(llm_records) / total, 4) if total else 0.0,
        "average_latency_ms": round(mean(latencies), 1) if latencies else 0.0,
        "total_tokens": tokens,
        "validation_runs": len(validation_records),
        "validation_first_pass_rate": (
            round(len(first_pass) / len(validation_records), 4) if validation_records else None
        ),
        "failure_reasons": dict(failures.most_common()),
        "routes": dict(routes.most_common()),
        "members": dict(members.most_common()),
    }


def render(metrics: dict[str, Any]) -> str:
    lines = [
        "Beankeeper trace metrics",
        f"总消息数: {metrics['total_messages']}",
        f"LLM 介入数: {metrics['llm_messages']}",
        f"LLM 介入率 (R_LLM): {metrics['llm_intervention_rate']:.2%}",
        f"平均延迟: {metrics['average_latency_ms']} ms",
        f"总 Token: {metrics['total_tokens']}",
    ]
    rate = metrics["validation_first_pass_rate"]
    lines.append(
        "校验首次通过率: "
        + ("n/a" if rate is None else f"{rate:.2%} ({metrics['validation_runs']} 次)")
    )
    lines.append("失败原因分布: " + (", ".join(f"{k}={v}" for k, v in metrics["failure_reasons"].items()) or "无"))
    lines.append("路由分布: " + ", ".join(f"{k}={v}" for k, v in metrics["routes"].items()))
    lines.append("成员分布: " + ", ".join(f"{k}={v}" for k, v in metrics["members"].items()))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report Beankeeper trace metrics")
    parser.add_argument("--trace-dir", default="data/traces")
    parser.add_argument("--since", default=None, help="ISO-8601 lower bound")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    since = None
    if args.since:
        since = datetime.fromisoformat(args.since)
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
    metrics = compute_metrics(load_records(args.trace_dir, since))
    print(json.dumps(metrics, ensure_ascii=False, indent=2) if args.json else render(metrics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
