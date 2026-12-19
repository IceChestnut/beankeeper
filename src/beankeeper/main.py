"""Unified entry point: build the harness, then start enabled adapters."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from beankeeper.adapters.base import AdapterPool
from beankeeper.adapters.cli_mock import CliMockAdapter
from beankeeper.config import AdapterConfig, ConfigError, load_all
from beankeeper.harness.core import Harness, build_harness
from beankeeper.models import InboundEvent


def create_adapter(adapter_config, settings, members, *, webhook_offset: int = 0):
    kind = adapter_config.type
    config = adapter_config.model_dump()
    if kind == "cli_mock":
        return CliMockAdapter(adapter_config.client_id, config, members=members)
    if kind == "telegram":
        from beankeeper.adapters.telegram import TelegramAdapter

        return TelegramAdapter(adapter_config.client_id, config, members=members)
    if kind == "slack":
        from beankeeper.adapters.slack import SlackAdapter

        return SlackAdapter(adapter_config.client_id, config, members=members)
    if kind == "qqbot":
        from beankeeper.adapters.qqbot import QQBotAdapter

        return QQBotAdapter(adapter_config.client_id, config, members=members)
    if kind == "wecom":
        from beankeeper.adapters.wecom import WeComAdapter

        config.setdefault("host", settings.webhook.host)
        config.setdefault("port", settings.webhook.port + webhook_offset)
        return WeComAdapter(adapter_config.client_id, config, members=members)
    if kind == "weixin_ilink":
        from beankeeper.adapters.weixin_ilink import WeixinILinkAdapter

        return WeixinILinkAdapter(adapter_config.client_id, config, members=members)
    raise ConfigError(f"unknown adapter type: {kind}")


def _handler(harness: Harness, pool: AdapterPool):
    async def handle(event: InboundEvent) -> None:
        outbound = await harness.handle(event)
        if outbound is not None:
            await pool.send(outbound)

    return handle


async def run(
    settings_path: str | Path = "config/settings.yaml",
    members_path: str | Path | None = None,
    *,
    mode: str = "all",
    llm=None,
) -> None:
    settings, members = load_all(settings_path, members_path)
    harness = build_harness(settings, members, llm=llm)
    pool = AdapterPool()
    enabled = [adapter for adapter in settings.adapters if adapter.enabled]
    if mode == "cli_mock":
        enabled = [adapter for adapter in enabled if adapter.type == "cli_mock"]
        if not enabled:
            enabled = [AdapterConfig(type="cli_mock", client_id="local")]
    elif mode == "serve":
        enabled = [adapter for adapter in enabled if adapter.type != "cli_mock"]
    for index, adapter_config in enumerate(enabled):
        pool.register(
            create_adapter(
                adapter_config,
                settings,
                members,
                webhook_offset=index,
            )
        )
    if not pool.adapters:
        harness.close()
        raise ConfigError("no enabled adapters; enable cli_mock or a chat platform in settings.yaml")

    on_event = _handler(harness, pool)
    try:
        if mode == "cli_mock" and len(pool.adapters) == 1:
            await pool.adapters[0].start(on_event)
        else:
            await pool.start_all(on_event)
    finally:
        await pool.stop_all()
        harness.close()


def cli() -> None:
    parser = argparse.ArgumentParser(prog="beankeeper")
    parser.add_argument("--config", default="config/settings.yaml", help="settings YAML path")
    parser.add_argument("--members", default=None, help="members YAML path")
    parser.add_argument(
        "--mode",
        default="all",
        choices=["all", "cli_mock", "serve"],
        help="which adapters to run",
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(args.config, args.members, mode=args.mode))
    except ConfigError as exc:
        raise SystemExit(f"configuration error: {exc}") from exc
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
