"""Slack Socket Mode adapter.

The optional ``slack-sdk`` dependency is imported lazily so the rest of the
project remains importable in a zero-network test environment.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from beankeeper.config import ConfigError, MembersConfig
from beankeeper.models import InboundEvent, OutboundMessage

from .base import BaseChannelAdapter, EventHandler
from .media import prepare_image

logger = logging.getLogger(__name__)


class SlackAdapter(BaseChannelAdapter):
    platform = "slack"

    def __init__(
        self,
        client_id: str,
        config: dict[str, Any],
        *,
        members: MembersConfig | None = None,
    ):
        super().__init__(client_id, config)
        self.members = members
        self.app_token = str(config.get("app_token", ""))
        self.bot_token = str(config.get("bot_token", ""))
        self.max_image_bytes = int(config.get("max_image_bytes", 5 * 1024 * 1024))
        self._stopped = False
        self._socket_client = None
        self._web_client = None
        self._http: httpx.AsyncClient | None = None

    async def start(self, on_event: EventHandler) -> None:
        if not self.app_token or not self.bot_token:
            raise ConfigError(f"slack adapter {self.client_id}: app_token and bot_token are required")
        try:
            from slack_sdk.socket_mode.aiohttp import SocketModeClient
            from slack_sdk.socket_mode.response import SocketModeResponse
            from slack_sdk.web.async_client import AsyncWebClient
        except ImportError as exc:
            raise ConfigError(
                "slack adapter requires the optional dependency: uv sync --extra slack"
            ) from exc

        self._web_client = AsyncWebClient(token=self.bot_token)
        self._socket_client = SocketModeClient(
            app_token=self.app_token,
            web_client=self._web_client,
        )

        async def listener(client, request):
            if request.type == "events_api":
                event = (request.payload or {}).get("event", {})
                inbound = await self.parse_event(event)
                if inbound is not None:
                    has_image_file = any(
                        str(item.get("mimetype", "")).startswith("image/")
                        for item in (event.get("files") or [])
                    )
                    if inbound.image_bytes is None and not inbound.text and has_image_file:
                        await self.send(
                            OutboundMessage(
                                platform=self.platform,
                                client_id=self.client_id,
                                chat_id=inbound.chat_id,
                                text="图片超过大小限制或下载失败，请压缩后重发。",
                            )
                        )
                    else:
                        await on_event(inbound)
            await client.send_socket_mode_response(
                SocketModeResponse(envelope_id=request.envelope_id)
            )

        self._socket_client.socket_mode_request_listeners.append(listener)
        try:
            await self._socket_client.connect()
            while not self._stopped:
                await asyncio.sleep(1)
        finally:
            await self._socket_client.close()

    async def parse_event(self, event: dict[str, Any]) -> InboundEvent | None:
        if event.get("type") != "message":
            return None
        if event.get("subtype") not in (None, "file_share") or event.get("bot_id"):
            return None
        text = event.get("text", "")
        files = event.get("files") or []
        image_bytes = None
        for file_info in files:
            if not str(file_info.get("mimetype", "")).startswith("image/"):
                continue
            url = file_info.get("url_private_download") or file_info.get("url_private")
            if url:
                image_bytes = await self._download(url)
            break
        return InboundEvent(
            platform=self.platform,
            client_id=self.client_id,
            platform_msg_id=event.get("client_msg_id") or f"{event.get('channel')}:{event.get('ts')}",
            chat_id=str(event.get("channel", "")),
            sender_id=str(event.get("user", "")),
            text=text,
            image_bytes=image_bytes,
            reply_context={"thread_ts": event.get("thread_ts") or event.get("ts")},
            received_at=datetime.now(UTC),
        )

    async def _download(self, url: str) -> bytes | None:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0)
        try:
            response = await self._http.get(
                url, headers={"Authorization": f"Bearer {self.bot_token}"}
            )
            response.raise_for_status()
            return prepare_image(response.content, self.max_image_bytes)
        except Exception:  # noqa: BLE001
            return None

    async def send(self, msg: OutboundMessage) -> None:
        if self._web_client is None:
            return
        kwargs: dict[str, Any] = {"channel": msg.chat_id, "text": msg.text}
        if msg.reply_context.get("thread_ts"):
            kwargs["thread_ts"] = msg.reply_context["thread_ts"]
        try:
            await self._web_client.chat_postMessage(**kwargs)
        except Exception:  # noqa: BLE001
            logger.warning("slack send failed for %s", msg.chat_id)

    async def stop(self) -> None:
        self._stopped = True
        if self._http is not None:
            await self._http.aclose()
            self._http = None
