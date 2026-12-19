"""Persistent state (idempotency, dedup, pending drafts)."""

from .store import StateStore

__all__ = ["StateStore"]

