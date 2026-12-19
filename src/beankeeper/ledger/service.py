"""The single write entry point for the Beancount ledger.

The service serializes validation, file replacement, native Beancount loading,
and git commits. It is intentionally synchronous underneath an ``asyncio.Lock``
so a family member's concurrent messages cannot interleave writes.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from filelock import FileLock, Timeout

from beankeeper.config import LedgerConfig, MembersConfig
from beankeeper.models import RecordResult, TransactionDraft, UndoResult
from beankeeper.state.store import StateStore

from .formatter import (
    canonical_fingerprint,
    format_transaction,
    new_tx_id,
    quantize_money,
)
from .git_ops import GitError, GitOps
from .validator import LedgerSnapshot, LedgerValidator


@dataclass
class _Backup:
    path: Path
    existed: bool
    content: bytes = b""


class LedgerService:
    def __init__(
        self,
        config: LedgerConfig,
        members: MembersConfig,
        *,
        store: StateStore | None = None,
        dedup_window_minutes: int = 10,
        clock: Callable[[], datetime] | None = None,
    ):
        self.config = config
        self.members = members
        self.store = store
        self.dedup_window_minutes = dedup_window_minutes
        self.clock = clock or (lambda: datetime.now(UTC))
        self.validator = LedgerValidator(config)
        self.git = GitOps(config.root, config.git)
        self._lock = asyncio.Lock()
        config.root.mkdir(parents=True, exist_ok=True)
        self._file_lock = FileLock(str(config.root / ".beankeeper.lock"), timeout=30)

    # ------------------------------------------------------------------ public
    async def record_transaction(
        self,
        draft: TransactionDraft,
        *,
        member_id: str,
        source: str,
        force: bool = False,
        tx_id: str | None = None,
    ) -> RecordResult:
        async with self._lock:
            return await asyncio.to_thread(
                self._record_sync,
                draft,
                member_id,
                source,
                force,
                tx_id,
            )

    async def undo_last(self, member_id: str, within_hours: int = 24) -> UndoResult:
        async with self._lock:
            return await asyncio.to_thread(self._undo_last_sync, member_id, within_hours)

    async def undo(self, tx_id: str, member_id: str) -> UndoResult:
        async with self._lock:
            return await asyncio.to_thread(self._undo_sync, tx_id, member_id)

    def snapshot(self) -> LedgerSnapshot:
        return self.validator.load_snapshot()

    # --------------------------------------------------------------- record
    def _record_sync(
        self,
        draft: TransactionDraft,
        member_id: str,
        source: str,
        force: bool,
        tx_id: str | None,
    ) -> RecordResult:
        try:
            normalized = self._normalize_draft(draft)
        except Exception as exc:  # noqa: BLE001 - invalid numeric values become a validation result
            return RecordResult(status="invalid", message=f"invalid transaction amount: {exc}")
        if normalized.status != "ready":
            return RecordResult(
                status="invalid",
                message=f"draft is not ready: {normalized.status}",
            )
        if member_id not in self.members.members:
            return RecordResult(status="error", message=f"unknown member: {member_id}")

        fingerprint = canonical_fingerprint(normalized, member_id)
        try:
            with self._file_lock:
                return self._record_locked(normalized, member_id, source, force, tx_id, fingerprint)
        except Timeout:
            return RecordResult(status="error", message="timed out waiting for the ledger file lock")
        except Exception as exc:  # noqa: BLE001 - convert to a bounded error result
            return RecordResult(status="error", message=f"ledger write failed: {exc}")

    def _record_locked(
        self,
        draft: TransactionDraft,
        member_id: str,
        source: str,
        force: bool,
        tx_id: str | None,
        fingerprint: str,
    ) -> RecordResult:
        now = self.clock()
        if self.store is not None and not force:
            duplicate = self.store.find_duplicate(
                fingerprint, self.dedup_window_minutes, now=now
            )
            if duplicate is not None:
                return RecordResult(
                    status="duplicate",
                    tx_id=duplicate.get("tx_id"),
                    fingerprint=fingerprint,
                    message=(
                        "疑似重复记账（10 分钟内相同金额、日期、商户与成员）。"
                        "如确需再记请回复 /force"
                    ),
                )

        snapshot = self.validator.load_snapshot()
        issues = self.validator.validate_draft(
            draft,
            today=now.date(),
            snapshot=snapshot,
            native_check=True,
        )
        if issues:
            return RecordResult(
                status="invalid",
                message="transaction validation failed",
                issues=issues,
                fingerprint=fingerprint,
            )

        chosen_tx_id = tx_id or new_tx_id(draft.tx_date)
        if chosen_tx_id in snapshot.tx_ids:
            return RecordResult(
                status="invalid",
                message=f"tx_id already exists: {chosen_tx_id}",
                issues=[],
                fingerprint=fingerprint,
            )

        assert draft.tx_date is not None
        month_path = self.config.month_path(draft.tx_date.year, draft.tx_date.month)
        index_path = self.config.index_path
        block = format_transaction(
            draft,
            member_id=member_id,
            source=source,
            tx_id=chosen_tx_id,
            recorded_at=now,
        )
        backups = [self._backup(path) for path in (month_path, index_path)]
        try:
            self._append_month(month_path, block)
            self._ensure_index_entry(index_path, month_path)
            # Re-load explicitly so the native error objects are available.
            from beancount import loader

            _, native_errors, _ = loader.load_file(str(self.config.main_path))
            if native_errors:
                self._restore_backups(backups)
                return RecordResult(
                    status="invalid",
                    message="the ledger did not load cleanly after the write",
                    issues=[
                        # Local import avoids a module-level cycle in the type model.
                        self._issue("beancount_error", str(getattr(error, "message", error)))
                        for error in native_errors[:10]
                    ],
                    fingerprint=fingerprint,
                )
            self.git.commit(
                [month_path, index_path],
                f"ledger: record {chosen_tx_id} ({member_id})",
            )
        except GitError as exc:
            self._restore_backups(backups)
            self.git.unstage([month_path, index_path])
            return RecordResult(status="error", message=str(exc), fingerprint=fingerprint)
        except Exception as exc:  # noqa: BLE001
            self._restore_backups(backups)
            self.git.unstage([month_path, index_path])
            return RecordResult(
                status="error",
                message=f"failed to write ledger transaction: {exc}",
                fingerprint=fingerprint,
            )

        if self.store is not None:
            self.store.record_dedup(fingerprint, chosen_tx_id, member_id, now=now)
        return RecordResult(
            status="recorded",
            tx_id=chosen_tx_id,
            fingerprint=fingerprint,
            message="recorded",
            file_path=str(month_path),
        )

    @staticmethod
    def _issue(code: str, message: str):
        from beankeeper.models import ValidationIssue

        return ValidationIssue(code=code, message=message)

    # ------------------------------------------------------------------ undo
    def _undo_last_sync(self, member_id: str, within_hours: int) -> UndoResult:
        try:
            with self._file_lock:
                snapshot = self.validator.load_snapshot()
                now = self.clock()
                cutoff = now - timedelta(hours=within_hours)
                candidates = []
                for entry in snapshot.entries:
                    from beancount.core import data

                    if not isinstance(entry, data.Transaction):
                        continue
                    if entry.meta.get("member") != member_id:
                        continue
                    recorded = self._recorded_at(entry)
                    if recorded is None:
                        recorded = datetime.combine(
                            entry.date, time(23, 59, 59), tzinfo=UTC
                        )
                    if recorded is not None and recorded < cutoff:
                        continue
                    candidates.append((recorded, entry))
                if not candidates:
                    return UndoResult(
                        status="not_found",
                        message="24 小时内没有找到可撤销的记录",
                    )
                _, entry = max(candidates, key=lambda item: item[0])
                return self._undo_entry(entry, member_id, snapshot)
        except Timeout:
            return UndoResult(status="error", message="timed out waiting for the ledger file lock")
        except Exception as exc:  # noqa: BLE001
            return UndoResult(status="error", message=f"undo failed: {exc}")

    def _undo_sync(self, tx_id: str, member_id: str) -> UndoResult:
        try:
            with self._file_lock:
                snapshot = self.validator.load_snapshot()
                from beancount.core import data

                for entry in snapshot.entries:
                    if isinstance(entry, data.Transaction) and entry.meta.get("tx_id") == tx_id:
                        if entry.meta.get("member") != member_id:
                            return UndoResult(
                                status="forbidden",
                                tx_id=tx_id,
                                message="不能撤销其他家庭成员的记录",
                            )
                        return self._undo_entry(entry, member_id, snapshot)
                return UndoResult(status="not_found", tx_id=tx_id, message="未找到该记录")
        except Timeout:
            return UndoResult(status="error", message="timed out waiting for the ledger file lock")
        except Exception as exc:  # noqa: BLE001
            return UndoResult(status="error", message=f"undo failed: {exc}")

    def _undo_entry(self, entry, member_id: str, snapshot: LedgerSnapshot) -> UndoResult:
        tx_id = str(entry.meta.get("tx_id", ""))
        file_path = self._locate_tx_file(tx_id, entry)
        if file_path is None:
            return UndoResult(status="error", tx_id=tx_id, message="could not locate the monthly file")
        original = file_path.read_text(encoding="utf-8")
        updated = self._remove_tx_block(original, tx_id)
        if updated == original:
            return UndoResult(status="error", tx_id=tx_id, message="could not isolate the transaction block")
        backup = self._backup(file_path)
        try:
            self._atomic_write(file_path, updated)
            from beancount import loader

            _, errors, _ = loader.load_file(str(self.config.main_path))
            if errors:
                self._restore_backups([backup])
                return UndoResult(
                    status="error",
                    tx_id=tx_id,
                    message="ledger would not load after undo; restored",
                )
            self.git.commit([file_path], f"ledger: revert {tx_id} ({member_id})")
        except Exception as exc:  # noqa: BLE001
            self._restore_backups([backup])
            self.git.unstage([file_path])
            return UndoResult(status="error", tx_id=tx_id, message=f"undo failed: {exc}")
        if self.store is not None:
            self.store.delete_dedup_for_tx(tx_id)
        return UndoResult(
            status="undone",
            tx_id=tx_id,
            file_path=str(file_path),
            message=f"已撤销 {tx_id}",
        )

    # --------------------------------------------------------------- helpers
    def _normalize_draft(self, draft: TransactionDraft) -> TransactionDraft:
        normalized = draft.model_copy(deep=True)
        if normalized.tx_date is None:
            normalized.tx_date = self.clock().date()
        for posting in normalized.postings:
            posting.currency = (posting.currency or self.config.currency).upper()
            posting.amount = quantize_money(posting.amount)
        return normalized

    def _append_month(self, path: Path, block: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            existing = path.read_text(encoding="utf-8")
            if existing and not existing.endswith("\n"):
                existing += "\n"
            separator = "\n" if existing.strip() else ""
            content = existing + separator + block
        else:
            content = block
        self._atomic_write(path, content)

    def _ensure_index_entry(self, index_path: Path, month_path: Path) -> None:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        existing = index_path.read_text(encoding="utf-8") if index_path.exists() else ""
        include = f'include "{month_path.name}"'
        if include in existing:
            return
        if existing and not existing.endswith("\n"):
            existing += "\n"
        self._atomic_write(index_path, existing + include + "\n")

    def _backup(self, path: Path) -> _Backup:
        if path.exists():
            return _Backup(path=path, existed=True, content=path.read_bytes())
        return _Backup(path=path, existed=False)

    def _restore_backups(self, backups: list[_Backup]) -> None:
        for backup in reversed(backups):
            try:
                if backup.existed:
                    backup.path.parent.mkdir(parents=True, exist_ok=True)
                    backup.path.write_bytes(backup.content)
                elif backup.path.exists():
                    backup.path.unlink()
            except OSError:
                pass

    @staticmethod
    def _atomic_write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def _recorded_at(self, entry) -> datetime | None:
        raw = entry.meta.get("recorded_at")
        if not raw:
            return None
        try:
            value = datetime.fromisoformat(str(raw))
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            return value
        except ValueError:
            return None

    def _locate_tx_file(self, tx_id: str, entry) -> Path | None:
        candidates: list[Path] = []
        filename = entry.meta.get("filename")
        if filename:
            path = Path(filename)
            try:
                path.resolve().relative_to(self.config.root.resolve())
                candidates.append(path)
            except ValueError:
                pass
        candidates.append(self.config.month_path(entry.date.year, entry.date.month))
        candidates.extend(sorted(self.config.transactions_path.glob("*.bean")))
        seen: set[Path] = set()
        for path in candidates:
            if path in seen or not path.exists():
                continue
            seen.add(path)
            if f'tx_id: "{tx_id}"' in path.read_text(encoding="utf-8"):
                return path
        return None

    @staticmethod
    def _remove_tx_block(text: str, tx_id: str) -> str:
        lines = text.splitlines(keepends=True)
        marker = f'tx_id: "{tx_id}"'
        marker_index = next((i for i, line in enumerate(lines) if marker in line), None)
        if marker_index is None:
            return text
        start = marker_index
        while start > 0 and (lines[start - 1].startswith((" ", "\t"))):
            start -= 1
        if start > 0 and lines[start - 1].strip() and not lines[start - 1].startswith((" ", "\t")):
            start -= 1
        end = start
        while end < len(lines):
            line = lines[end]
            if end > start and line.strip() and not line.startswith((" ", "\t")):
                break
            end += 1
        del lines[start:end]
        return "".join(lines)
