"""Deterministic ledger boundary.

Nothing outside this package may write a ``.bean`` file. The harness talks to
``LedgerService`` only, and the model never receives this package as a tool.
"""

from .service import LedgerService

__all__ = ["LedgerService"]

