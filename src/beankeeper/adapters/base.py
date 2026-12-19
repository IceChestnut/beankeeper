"""Common adapter contract and precise outbound routing pool."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any

from beankeeper.models import InboundEvent, OutboundMessage

EventHandler = Callable[[InboundEvent], Awaitable[None]]
logger = logging.getLogger(__name__)


class BaseChannelAdapter(ABC):
    platform: str = ""

    def __init__(self, client_id: str, config: dict[str, Any]):
        self.client_id = client_id
        self.config = config

    @property
    def key(self) -> tuple[str, str]:
        return self.platform, self.client_id

    @abstractmethod
    async def start(self, on_event: EventHandler) -> None:
        ...

    @abstractmethod
    async def stop(self) -> None:
        ...

    @abstractmethod
    async def send(self, msg: OutboundMessage) -> None:
        ...


class AdapterPool:
    def __init__(self):
        self._adapters: dict[tuple[str, str], BaseChannelAdapter] = {}
        self._tasks: list[asyncio.Task] = []

    def register(self, adapter: BaseChannelAdapter) -> None:
        if adapter.key in self._adapters:
            raise ValueError(f"duplicate adapter key: {adapter.key}")
        self._adapters[adapter.key] = adapter

    def get(self, platform: str, client_id: str) -> BaseChannelAdapter | None:
        return self._adapters.get((platform, client_id))

    @property
    def adapters(self) -> list[BaseChannelAdapter]:
        return list(self._adapters.values())

    async def send(self, msg: OutboundMessage) -> None:
        adapter = self.get(msg.platform, msg.client_id)
        if adapter is None:
            raise LookupError(f"no adapter for {msg.platform}:{msg.client_id}")
        await adapter.send(msg)

    async def start_all(self, on_event: EventHandler) -> None:
        self._tasks = [
            asyncio.create_task(adapter.start(on_event), name=f"{adapter.platform}:{adapter.client_id}")
            for adapter in self.adapters
        ]
        try:
            await asyncio.gather(*self._tasks)
        finally:
            await self.stop_all()

    async def stop_all(self) -> None:
        for adapter in self.adapters:
            try:
                await adapter.stop()
            except Exception:  # best effort shutdown
                logger.exception("adapter %s failed to stop cleanly", adapter.key)
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
