"""Chat platform adapters.

Adapters are intentionally outside the harness/ledger core. They translate a
platform payload into ``InboundEvent`` and an ``OutboundMessage`` back.
"""

from .base import AdapterPool, BaseChannelAdapter

__all__ = ["AdapterPool", "BaseChannelAdapter"]

