"""Append-only JSONL observability."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from filelock import FileLock

from beankeeper.models import InboundEvent, TraceRecord


class TraceRecorder:
    def __init__(self, trace_dir: str | Path, clock=None):
        self.trace_dir = Path(trace_dir)
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    def start(self, event: InboundEvent, *, member_id: str | None, route: str) -> TraceRecord:
        now = self.clock()
        preview = event.text.replace("\n", " ").strip()
        return TraceRecord(
            trace_id=f"trace_{uuid.uuid4().hex}",
            timestamp=now,
            platform=event.platform,
            client_id=event.client_id,
            platform_msg_id=event.platform_msg_id,
            chat_id=event.chat_id,
            sender_id=event.sender_id,
            member_id=member_id,
            route=route,
            status="processing",
            text_preview=preview[:200],
            text_length=len(event.text),
            image_present=event.image_bytes is not None,
            image_size=len(event.image_bytes or b""),
        )

    def write(self, record: TraceRecord) -> Path:
        day = record.timestamp.astimezone().strftime("%Y-%m-%d")
        path = self.trace_dir / f"{day}.jsonl"
        line = json.dumps(record.model_dump(mode="json"), ensure_ascii=False, default=str)
        with (
            self._lock,
            FileLock(str(path) + ".lock", timeout=10),
            path.open("a", encoding="utf-8", newline="\n") as handle,
        ):
            handle.write(line + "\n")
            handle.flush()
        return path

    @staticmethod
    def read(path: str | Path) -> list[dict]:
        records = []
        with Path(path).open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    records.append(json.loads(line))
        return records
