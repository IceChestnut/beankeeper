"""SQLite state that must survive restarts.

Three small tables are intentional:

* ``processed_messages``: platform-level idempotency;
* ``tx_dedup``: business-content duplicate detection in a time window;
* ``pending_drafts``: a single multi-turn clarification slot per member.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from beankeeper.models import TransactionDraft


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    platform TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    platform_msg_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'processing',
                    PRIMARY KEY (platform, client_id, platform_msg_id)
                );
                CREATE TABLE IF NOT EXISTS tx_dedup (
                    fingerprint TEXT PRIMARY KEY,
                    tx_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tx_dedup_created
                    ON tx_dedup(created_at);
                CREATE TABLE IF NOT EXISTS pending_drafts (
                    member_id TEXT PRIMARY KEY,
                    draft_json TEXT NOT NULL,
                    original_text TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'clarification'
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def claim_message(self, platform: str, client_id: str, platform_msg_id: str) -> bool:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages
                    (platform, client_id, platform_msg_id, created_at, status)
                VALUES (?, ?, ?, ?, 'processing')
                """,
                (platform, client_id, platform_msg_id, _utc_now().isoformat()),
            )
            return cursor.rowcount == 1

    def is_message_processed(self, platform: str, client_id: str, platform_msg_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM processed_messages
                WHERE platform=? AND client_id=? AND platform_msg_id=?
                """,
                (platform, client_id, platform_msg_id),
            ).fetchone()
            return row is not None

    def set_message_status(
        self, platform: str, client_id: str, platform_msg_id: str, status: str
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE processed_messages SET status=?
                WHERE platform=? AND client_id=? AND platform_msg_id=?
                """,
                (status, platform, client_id, platform_msg_id),
            )

    def find_duplicate(
        self,
        fingerprint: str,
        window_minutes: int = 10,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now = _as_utc(now or _utc_now())
        cutoff = now - timedelta(minutes=window_minutes)
        with self._lock:
            row = self._conn.execute(
                "SELECT fingerprint, tx_id, member_id, created_at FROM tx_dedup WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
        if row is None:
            return None
        created = _as_utc(datetime.fromisoformat(row["created_at"]))
        if created < cutoff:
            return None
        return dict(row)

    def record_dedup(
        self,
        fingerprint: str,
        tx_id: str,
        member_id: str,
        now: datetime | None = None,
    ) -> None:
        now = _as_utc(now or _utc_now())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO tx_dedup(fingerprint, tx_id, member_id, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    tx_id=excluded.tx_id,
                    member_id=excluded.member_id,
                    created_at=excluded.created_at
                """,
                (fingerprint, tx_id, member_id, now.isoformat()),
            )

    def delete_dedup_for_tx(self, tx_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM tx_dedup WHERE tx_id=?", (tx_id,))

    def save_pending(
        self,
        member_id: str,
        draft: TransactionDraft,
        original_text: str,
        ttl_minutes: int = 15,
        kind: str = "clarification",
        now: datetime | None = None,
    ) -> None:
        now = _as_utc(now or _utc_now())
        expires = now + timedelta(minutes=ttl_minutes)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO pending_drafts(member_id, draft_json, original_text, expires_at, kind)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(member_id) DO UPDATE SET
                    draft_json=excluded.draft_json,
                    original_text=excluded.original_text,
                    expires_at=excluded.expires_at,
                    kind=excluded.kind
                """,
                (member_id, draft.model_dump_json(), original_text, expires.isoformat(), kind),
            )

    def get_pending(
        self, member_id: str, now: datetime | None = None
    ) -> dict[str, Any] | None:
        now = _as_utc(now or _utc_now())
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM pending_drafts WHERE member_id=?", (member_id,)
            ).fetchone()
            if row is None:
                return None
            if _as_utc(datetime.fromisoformat(row["expires_at"])) < now:
                self._conn.execute("DELETE FROM pending_drafts WHERE member_id=?", (member_id,))
                return None
        result = dict(row)
        result["draft"] = TransactionDraft.model_validate_json(result.pop("draft_json"))
        return result

    def clear_pending(self, member_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM pending_drafts WHERE member_id=?", (member_id,))

    def pending_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM pending_drafts").fetchone()
            return int(row["n"])
