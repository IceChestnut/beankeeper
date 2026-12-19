"""Telegram Bot API long-polling adapter (multi-bot friendly)."""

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


class TelegramAdapter(BaseChannelAdapter):
    platform = "telegram"

    def __init__(
        self,
        client_id: str,
        config: dict[str, Any],
        *,
        members: MembersConfig | None = None,
    ):
        super().__init__(client_id, config)
        self.members = members
        self.token = str(config.get("token", ""))
        self.poll_timeout = int(config.get("poll_timeout", 25))
        self.max_image_bytes = int(config.get("max_image_bytes", 5 * 1024 * 1024))
        self._offset = 0
        self._stopped = False
        self._client: httpx.AsyncClient | None = None

    @property
    def api_base(self) -> str:
        return f"https://api.telegram.org/bot{self.token}"

    def _client_or_create(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0))
        return self._client

    async def start(self, on_event: EventHandler) -> None:
        if not self.token:
            raise ConfigError(f"telegram adapter {self.client_id}: token is empty")
        client = self._client_or_create()
        while not self._stopped:
            try:
                response = await client.get(
                    f"{self.api_base}/getUpdates",
                    params={
                        "offset": self._offset,
                        "timeout": self.poll_timeout,
                        "allowed_updates": '["message"]',
                    },
                    timeout=self.poll_timeout + 10,
                )
                response.raise_for_status()
                payload = response.json()
                for update in payload.get("result", []):
                    self._offset = max(self._offset, int(update["update_id"]) + 1)
                    event = self.parse_update(update)
                    if event is not None:
                        file_id = event.reply_context.pop("photo_file_id", None)
                        if file_id:
                            image = await self._download_photo(file_id)
                            event.image_bytes = image
                            if image is None and not event.text:
                                await self.send(
                                    OutboundMessage(
                                        platform=self.platform,
                                        client_id=self.client_id,
                                        chat_id=event.chat_id,
                                        text="图片超过大小限制或下载失败，请压缩后重发。",
                                    )
                                )
                                continue
                        await on_event(event)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the long poll alive
                await asyncio.sleep(3)

    def parse_update(self, update: dict[str, Any]) -> InboundEvent | None:
        message = update.get("message") or update.get("edited_message")
        if not message:
            return None
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        if sender.get("is_bot"):
            return None
        text = message.get("text") or message.get("caption") or ""
        photos = message.get("photo") or []
        photo_file_id = photos[-1].get("file_id") if photos else None
        image_bytes = None
        received = datetime.fromtimestamp(
            int(message.get("date", datetime.now(UTC).timestamp())),
            tz=UTC,
        )
        return InboundEvent(
            platform=self.platform,
            client_id=self.client_id,
            platform_msg_id=f"{chat.get('id')}:{message.get('message_id')}",
            chat_id=str(chat.get("id", "")),
            sender_id=str(sender.get("id", "")),
            text=text,
            image_bytes=image_bytes,
            reply_context={
                "message_id": message.get("message_id"),
                "photo_file_id": photo_file_id,
            },
            received_at=received,
        )

    async def _download_photo(self, file_id: str) -> bytes | None:
        client = self._client_or_create()
        try:
            file_response = await client.get(
                f"{self.api_base}/getFile", params={"file_id": file_id}
            )
            file_response.raise_for_status()
            file_path = file_response.json()["result"]["file_path"]
            response = await client.get(
                f"https://api.telegram.org/file/bot{self.token}/{file_path}"
            )
            response.raise_for_status()
            return prepare_image(response.content, self.max_image_bytes)
        except Exception:  # noqa: BLE001
            return None

    async def send(self, msg: OutboundMessage) -> None:
        if not self.token:
            return
        client = self._client_or_create()
        payload: dict[str, Any] = {
            "chat_id": msg.chat_id,
            "text": msg.text,
            "disable_web_page_preview": True,
        }
        if msg.reply_context.get("message_id"):
            payload["reply_to_message_id"] = msg.reply_context["message_id"]
        try:
            await client.post(f"{self.api_base}/sendMessage", json=payload)
        except Exception:  # noqa: BLE001 - outbound failure must not crash polling
            logger.warning("telegram send failed for chat %s", msg.chat_id)

    async def stop(self) -> None:
        self._stopped = True
        if self._client is not None:
            await self._client.aclose()
            self._client = None
