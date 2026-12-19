"""WeChat iLink long-polling adapter with a configurable HTTP contract.

iLink deployments vary; the endpoints and field names below are configurable
and the parser accepts the common ``messages``/``data`` envelopes. Each account
gets its own adapter instance, so a family can run several iLink identities.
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


class WeixinILinkAdapter(BaseChannelAdapter):
    platform = "weixin_ilink"

    def __init__(
        self,
        client_id: str,
        config: dict[str, Any],
        *,
        members: MembersConfig | None = None,
    ):
        super().__init__(client_id, config)
        self.members = members
        self.base_url = str(config.get("base_url", "")).rstrip("/")
        self.token = str(config.get("token", ""))
        self.poll_path = str(config.get("poll_path", "/messages"))
        self.send_path = str(config.get("send_path", "/messages/send"))
        self.poll_interval = float(config.get("poll_interval", 2.0))
        self.max_image_bytes = int(config.get("max_image_bytes", 5 * 1024 * 1024))
        self._cursor = ""
        self._stopped = False
        self._http: httpx.AsyncClient | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(40.0, connect=10.0),
                headers={"Authorization": f"Bearer {self.token}"},
            )
        return self._http

    async def start(self, on_event: EventHandler) -> None:
        if not self.base_url or not self.token:
            raise ConfigError(
                f"weixin_ilink adapter {self.client_id}: base_url and token are required"
            )
        client = self._client()
        while not self._stopped:
            try:
                response = await client.get(
                    f"{self.base_url}{self.poll_path}",
                    params={"cursor": self._cursor},
                    timeout=35.0,
                )
                response.raise_for_status()
                payload = response.json()
                messages = payload.get("messages") or payload.get("data") or []
                if isinstance(messages, dict):
                    messages = messages.get("items", [])
                for item in messages:
                    event = await self.parse_message(item)
                    if event is not None:
                        has_image = any(
                            key in item for key in ("image_url", "image", "media_url")
                        )
                        if event.image_bytes is None and not event.text and has_image:
                            await self.send(
                                OutboundMessage(
                                    platform=self.platform,
                                    client_id=self.client_id,
                                    chat_id=event.chat_id,
                                    text="图片超过大小限制或下载失败，请压缩后重发。",
                                )
                            )
                        else:
                            await on_event(event)
                cursor = payload.get("cursor") or payload.get("next_cursor")
                if cursor is None and isinstance(payload.get("data"), dict):
                    cursor = payload["data"].get("cursor") or payload["data"].get("next_cursor")
                if cursor is not None:
                    self._cursor = str(cursor)
                if not messages:
                    await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep long polling alive
                await asyncio.sleep(self.poll_interval)

    async def parse_message(self, item: dict[str, Any]) -> InboundEvent | None:
        if not isinstance(item, dict):
            return None
        sender = (
            item.get("sender")
            or item.get("from")
            or item.get("from_user")
            or item.get("user_id")
            or ""
        )
        chat_id = item.get("chat_id") or item.get("conversation_id") or sender
        message_id = item.get("msg_id") or item.get("message_id") or item.get("id")
        if not message_id or not sender:
            return None
        text = item.get("text") or item.get("content") or ""
        image_bytes = None
        image_url = item.get("image_url") or item.get("image") or item.get("media_url")
        if image_url:
            image_bytes = await self._download(str(image_url))
        return InboundEvent(
            platform=self.platform,
            client_id=self.client_id,
            platform_msg_id=str(message_id),
            chat_id=str(chat_id),
            sender_id=str(sender),
            text=str(text),
            image_bytes=image_bytes,
            reply_context={
                "context_token": item.get("context_token") or item.get("reply_token") or ""
            },
            received_at=datetime.now(UTC),
        )

    async def _download(self, url: str) -> bytes | None:
        try:
            response = await self._client().get(url)
            response.raise_for_status()
            return prepare_image(response.content, self.max_image_bytes)
        except Exception:  # noqa: BLE001
            return None

    async def send(self, msg: OutboundMessage) -> None:
        payload = {
            "to": msg.chat_id,
            "text": msg.text,
            "context_token": msg.reply_context.get("context_token", ""),
        }
        try:
            await self._client().post(f"{self.base_url}{self.send_path}", json=payload)
        except Exception:  # noqa: BLE001
            logger.warning("ilink send failed for %s", msg.chat_id)

    async def stop(self) -> None:
        self._stopped = True
        if self._http is not None:
            await self._http.aclose()
            self._http = None
