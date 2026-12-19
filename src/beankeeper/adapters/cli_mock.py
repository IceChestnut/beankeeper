r"""Local multi-member terminal simulator.

This is the development adapter required by the spec. It supports:

    /as husband
    /img C:\path\to\receipt.jpg
    微信花了 20 买水果
    /quit
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from beankeeper.config import MembersConfig
from beankeeper.models import InboundEvent, OutboundMessage

from .base import BaseChannelAdapter, EventHandler
from .media import prepare_image


class CliMockAdapter(BaseChannelAdapter):
    platform = "cli_mock"

    def __init__(
        self,
        client_id: str,
        config: dict[str, Any],
        *,
        members: MembersConfig | None = None,
    ):
        super().__init__(client_id, config)
        self.members = members
        default_sender = config.get("sender_id")
        if not default_sender and members and members.members:
            default_sender = next(iter(members.members))
        self.sender_id = default_sender or "husband"
        self._pending_image: bytes | None = None
        self._stopped = False
        self._max_image_bytes = int(config.get("max_image_bytes", 5 * 1024 * 1024))

    async def start(self, on_event: EventHandler) -> None:
        print(
            "Beankeeper CLI mock. 输入 /help 查看帮助；"
            f"当前身份：{self.sender_id}。"
        )
        while not self._stopped:
            try:
                line = await asyncio.to_thread(input, "you> ")
            except (EOFError, KeyboardInterrupt):
                break
            line = line.strip()
            if not line:
                if self._pending_image is None:
                    continue
                line = "（图片）"
            if line.startswith("/"):
                if await self._handle_local_command(line):
                    continue
                if line == "/quit":
                    break
            image = self._pending_image
            self._pending_image = None
            event = InboundEvent(
                platform=self.platform,
                client_id=self.client_id,
                platform_msg_id=f"cli_{uuid.uuid4().hex}",
                chat_id="cli",
                sender_id=self.sender_id,
                text="" if line == "（图片）" else line,
                image_bytes=image,
                reply_context={},
                received_at=datetime.now(UTC),
            )
            await on_event(event)

    async def _handle_local_command(self, line: str) -> bool:
        parts = line.split(maxsplit=1)
        command = parts[0].lower()
        argument = parts[1].strip() if len(parts) > 1 else ""
        if command == "/as":
            if not argument:
                names = ", ".join(self.members.members) if self.members else "husband"
                print(f"可用身份：{names}")
                return True
            if self.members is not None and argument not in self.members.members:
                print(f"未知成员：{argument}")
                return True
            self.sender_id = argument
            print(f"已切换身份：{self.sender_id}")
            return True
        if command == "/img":
            if not argument:
                print("用法：/img C:\\path\\to\\receipt.jpg")
                return True
            path = Path(argument).expanduser()
            if not path.exists():
                print(f"图片不存在：{path}")
                return True
            data = path.read_bytes()
            if len(data) > self._max_image_bytes:
                print(f"图片超过 {self._max_image_bytes // (1024 * 1024)}MB，已拒收。")
                return True
            prepared = prepare_image(data, self._max_image_bytes)
            if prepared is None:
                print("图片无法读取或压缩到大小限制内，已拒收。")
                return True
            self._pending_image = prepared
            print("图片已缓存，请继续输入这笔消费的文字说明。")
            return True
        if command == "/help":
            print(
                "本地命令：/as <member> 切换身份；/img <path> 发送小票；"
                "/quit 退出。\n"
                "业务指令：/month、/balance、/undo、/cancel、/force。"
            )
            return True
        if command == "/quit":
            self._stopped = True
            return False
        return False

    async def send(self, msg: OutboundMessage) -> None:
        print(f"bot> {msg.text}")

    async def stop(self) -> None:
        self._stopped = True
