"""Official QQ Bot API v2 adapter.

The protocol follows Hermes Agent's ``qqbot`` platform plugin: an App ID and
Client Secret obtain an access token, ``/gateway`` returns the bot WebSocket,
and inbound C2C / group @-mention / guild / guild-DM events are routed to the
same identity table as every other channel. Replies use the QQ REST API.

Only the capabilities Beankeeper needs are implemented: text and receipt-image
inbound messages plus text replies. Voice transcription, inline keyboards and
outbound media uploads are intentionally not part of this adapter.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import re
import socket
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from beankeeper.config import ConfigError, MembersConfig
from beankeeper.models import InboundEvent, OutboundMessage

from .base import BaseChannelAdapter, EventHandler
from .media import prepare_image

logger = logging.getLogger(__name__)

PLATFORM_NAME = "qqbot"
API_BASE = "https://api.sgroup.qq.com"
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
GATEWAY_PATH = "/gateway"
MAX_MESSAGE_LENGTH = 4000
MSG_TYPE_TEXT = 0
MSG_TYPE_MARKDOWN = 2

# Same default intents as Hermes: group/C2C, public guild messages, guild DMs
# and interaction events. Guild-message events additionally need the QQ portal
# intent enabled on the bot itself.
DEFAULT_INTENTS = (1 << 25) | (1 << 30) | (1 << 12) | (1 << 26)

RECONNECT_BACKOFF = (2.0, 5.0, 10.0, 30.0, 60.0)
RATE_LIMIT_DELAY = 60.0
QUICK_DISCONNECT_THRESHOLD = 5.0
MAX_QUICK_DISCONNECTS = 3

FATAL_CLOSE_CODES = {
    4001: "invalid opcode",
    4002: "invalid payload",
    4010: "invalid shard",
    4011: "sharding required",
    4012: "invalid API version",
    4013: "invalid intent",
    4014: "intent not authorized",
    4914: "offline or sandbox-only",
    4915: "banned",
}
SESSION_INVALID_CLOSE_CODES = {4006, 4007} | set(range(4900, 4914))

INBOUND_EVENTS = {
    "C2C_MESSAGE_CREATE",
    "GROUP_AT_MESSAGE_CREATE",
    "GUILD_MESSAGE_CREATE",
    "GUILD_AT_MESSAGE_CREATE",
    "DIRECT_MESSAGE_CREATE",
}

IMAGE_REJECTION_TEXT = "图片超过大小限制或下载失败，请压缩后重发。"


class QQBotAPIError(RuntimeError):
    """A QQ Bot REST error with structured HTTP and QQ business codes."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: int | None = None,
        err_code: int | None = None,
    ):
        self.status_code = status_code
        self.code = code
        self.err_code = err_code
        super().__init__(message)


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_timestamp(raw: Any) -> datetime:
    if isinstance(raw, bool):
        raw = None
    if isinstance(raw, (int, float)):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            return datetime.fromtimestamp(int(raw) / 1000, tz=UTC)
    elif isinstance(raw, str) and raw.strip():
        value = raw.strip()
        if value.isdigit():
            with contextlib.suppress(ValueError, OverflowError, OSError):
                return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
        with contextlib.suppress(ValueError):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
    return datetime.now(UTC)


def _strip_at_mention(content: str) -> str:
    return re.sub(r"^@\S+\s*", "", content.strip())


def _split_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    if not text:
        return []
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit + 1)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def _public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    return bool(address.is_global) and not address.is_multicast


async def is_safe_media_url(url: str) -> bool:
    """Allow only HTTP(S) media URLs resolving exclusively to public addresses."""
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or parsed.username or parsed.password:
            return False
        host = parsed.hostname
        if not host or host.lower() == "localhost" or host.lower().endswith(".localhost"):
            return False
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except (OSError, UnicodeError):
            return False
        if not infos:
            return False
        return all(_public_address(str(info[4][0])) for info in infos)
    return _public_address(host)


class QQBotAdapter(BaseChannelAdapter):
    platform = PLATFORM_NAME

    def __init__(
        self,
        client_id: str,
        config: dict[str, Any],
        *,
        members: MembersConfig | None = None,
    ):
        super().__init__(client_id, config)
        self.members = members
        self.app_id = str(config.get("app_id") or "").strip()
        self.client_secret = str(config.get("client_secret") or "").strip()
        self.markdown_support = bool(config.get("markdown_support", True))
        self.api_base = str(config.get("api_base") or API_BASE).rstrip("/")
        self.token_url = str(config.get("token_url") or TOKEN_URL)
        self.request_timeout = float(config.get("request_timeout", 30.0))
        self.max_image_bytes = int(config.get("max_image_bytes", 5 * 1024 * 1024))
        self.max_download_bytes = int(
            config.get("max_download_bytes", max(20 * 1024 * 1024, self.max_image_bytes * 4))
        )
        self.intents = int(config.get("intents", DEFAULT_INTENTS))
        shard = config.get("shard", [0, 1])
        self.shard = list(shard) if isinstance(shard, (list, tuple)) and len(shard) == 2 else [0, 1]

        self._client: httpx.AsyncClient | None = None
        self._access_token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()

        self._ws: Any = None
        self._heartbeat_task: asyncio.Task | None = None
        self._handler_tasks: set[asyncio.Task] = set()
        self._heartbeat_interval = 30.0
        self._last_ack: float | None = None
        self._session_id: str | None = None
        self._last_seq: int | None = None
        self._reconnect_requested = False
        self._seq = 0
        self._chat_types: dict[str, str] = {}

        self._on_event: EventHandler | None = None
        self._stopped = False
        self._stop_event = asyncio.Event()

    @property
    def _log_tag(self) -> str:
        return f"QQBot:{self.app_id}" if self.app_id else "QQBot"

    def _client_or_create(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0))
        return self._client

    # ── Access token and REST ──────────────────────────────────────────────

    def _token_fresh(self) -> bool:
        return bool(self._access_token) and time.time() < self._token_expires_at - 60

    def _invalidate_token(self) -> None:
        self._access_token = None
        self._token_expires_at = 0.0

    async def _ensure_token(self) -> str:
        if self._token_fresh():
            return str(self._access_token)
        async with self._token_lock:
            if self._token_fresh():
                return str(self._access_token)
            client = self._client_or_create()
            try:
                response = await client.post(
                    self.token_url,
                    json={"appId": self.app_id, "clientSecret": self.client_secret},
                    timeout=self.request_timeout,
                )
            except httpx.TimeoutException as exc:
                raise RuntimeError("QQ Bot access token request timed out") from exc
            response.raise_for_status()
            data = response.json()
            token = data.get("access_token") if isinstance(data, dict) else None
            if not token:
                raise RuntimeError("QQ Bot access token response missing access_token")
            expires_in = _to_int(data.get("expires_in"))
            self._access_token = str(token)
            self._token_expires_at = time.time() + (expires_in if expires_in is not None else 7200)
            logger.info("[%s] access token refreshed", self._log_tag)
            return self._access_token

    async def _api_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        auth_retry: bool = True,
    ) -> dict[str, Any]:
        client = self._client_or_create()
        response: httpx.Response | None = None
        for attempt in range(2):
            token = await self._ensure_token()
            headers = {
                "Authorization": f"QQBot {token}",
                "Content-Type": "application/json",
            }
            try:
                response = await client.request(
                    method,
                    f"{self.api_base}{path}",
                    headers=headers,
                    json=body,
                    timeout=timeout or self.request_timeout,
                )
            except httpx.TimeoutException as exc:
                raise RuntimeError(f"QQ Bot API timeout [{path}]") from exc
            if response.status_code == 401 and auth_retry and attempt == 0:
                self._invalidate_token()
                continue
            break
        assert response is not None
        try:
            data = response.json() if response.content else {}
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if response.status_code >= 400:
            code = _to_int(data.get("code"))
            err_code = _to_int(data.get("err_code"))
            parts = []
            if code is not None:
                parts.append(f"QQ code {code}")
            if err_code is not None and err_code != code:
                parts.append(f"err_code {err_code}")
            suffix = f" ({', '.join(parts)})" if parts else ""
            raise QQBotAPIError(
                f"QQ Bot API error [{response.status_code}] {path}{suffix}: "
                f"{data.get('message', data)}",
                status_code=response.status_code,
                code=code,
                err_code=err_code,
            )
        return data

    def _next_seq(self) -> int:
        self._seq = (self._seq % 65535) + 1
        return self._seq

    # ── Gateway connection ─────────────────────────────────────────────────

    async def _connect_ws(self, url: str):
        return await ws_connect(
            url,
            additional_headers={"User-Agent": "Beankeeper-QQBot/0.1"},
            open_timeout=20.0,
            close_timeout=5.0,
            ping_interval=20.0,
            ping_timeout=20.0,
            max_size=2 * 1024 * 1024,
        )

    async def _sleep_or_stop(self, delay: float) -> bool:
        if delay <= 0:
            return self._stopped
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            return True
        except TimeoutError:
            return self._stopped

    async def start(self, on_event: EventHandler) -> None:
        if not self.app_id or not self.client_secret:
            raise ConfigError(
                f"qqbot adapter {self.client_id}: app_id and client_secret are required"
            )
        self._on_event = on_event
        self._stopped = False
        self._stop_event = asyncio.Event()
        backoff_idx = 0
        quick_disconnects = 0
        while not self._stopped:
            started = time.monotonic()
            action = await self._run_connection()
            if self._stopped:
                break
            if action == "fatal":
                break
            duration = time.monotonic() - started
            if action == "rate_limited":
                delay = RATE_LIMIT_DELAY
            elif action == "requested":
                # Server-requested reconnects (op 7/9) are normal lifecycle
                # events, not a failed connection attempt.
                backoff_idx = 0
                quick_disconnects = 0
                delay = RECONNECT_BACKOFF[0]
            else:
                # Only a socket the server actually closed right after opening is
                # evidence of a permissions/configuration problem. Network errors
                # before a connection is established must keep retrying forever.
                if action == "reconnect" and duration < QUICK_DISCONNECT_THRESHOLD:
                    quick_disconnects += 1
                    if quick_disconnects >= MAX_QUICK_DISCONNECTS:
                        logger.error(
                            "[%s] too many quick disconnects; check App ID/Secret and bot permissions",
                            self._log_tag,
                        )
                        break
                else:
                    quick_disconnects = 0
                if duration >= 30.0:
                    backoff_idx = 0
                delay = RECONNECT_BACKOFF[min(backoff_idx, len(RECONNECT_BACKOFF) - 1)]
                backoff_idx = min(backoff_idx + 1, len(RECONNECT_BACKOFF) - 1)
            logger.info("[%s] reconnecting in %.1fs", self._log_tag, delay)
            if await self._sleep_or_stop(delay):
                break

    async def _run_connection(self) -> str:
        self._reconnect_requested = False
        self._heartbeat_interval = 30.0
        self._last_ack = None
        ws = None
        try:
            await self._ensure_token()
            gateway = await self._api_request("GET", GATEWAY_PATH)
            url = str(gateway.get("url") or "")
            if not url.startswith(("wss://", "ws://")):
                raise RuntimeError("QQ Bot gateway response missing a ws(s) url")
            ws = await self._connect_ws(url)
            self._ws = ws
            logger.info("[%s] WebSocket connected", self._log_tag)
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(ws), name=f"qqbot-heartbeat:{self.client_id}"
            )
            while not self._stopped:
                raw = await ws.recv()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                payload = self._parse_json(raw)
                if payload is None:
                    continue
                await self._handle_payload(payload, ws)
                if self._reconnect_requested:
                    break
            return "requested"
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as exc:
            if self._stopped:
                return "requested"
            code = exc.rcvd.code if exc.rcvd is not None else None
            reason = exc.rcvd.reason if exc.rcvd is not None else ""
            logger.warning("[%s] WebSocket closed: code=%s reason=%s", self._log_tag, code, reason)
            if code in FATAL_CLOSE_CODES:
                logger.error(
                    "[%s] QQ Bot is %s; check QQ Open Platform", self._log_tag, FATAL_CLOSE_CODES[code]
                )
                return "fatal"
            if code == 4004:
                self._invalidate_token()
            if code in SESSION_INVALID_CLOSE_CODES:
                self._session_id = None
                self._last_seq = None
            if code == 4008:
                return "rate_limited"
            return "reconnect"
        except Exception as exc:  # noqa: BLE001 - a network hiccup must not kill the adapter
            if not self._stopped:
                logger.warning("[%s] WebSocket error: %s", self._log_tag, exc)
            return "error"
        finally:
            self._ws = None
            heartbeat = self._heartbeat_task
            self._heartbeat_task = None
            if heartbeat is not None and heartbeat is not asyncio.current_task():
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await heartbeat
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()

    @staticmethod
    def _parse_json(raw: Any) -> dict[str, Any] | None:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    async def _handle_payload(self, payload: dict[str, Any], ws: Any) -> None:
        op = payload.get("op")
        event_type = payload.get("t")
        seq = payload.get("s")
        data = payload.get("d")
        if (
            isinstance(seq, int)
            and not isinstance(seq, bool)
            and (self._last_seq is None or seq > self._last_seq)
        ):
            self._last_seq = seq

        if op == 10:
            hello = data if isinstance(data, dict) else {}
            interval_ms = _to_int(hello.get("heartbeat_interval")) or 30000
            self._heartbeat_interval = max(0.1, interval_ms / 1000.0 * 0.8)
            self._last_ack = time.monotonic()
            if self._session_id and self._last_seq is not None:
                await self._send_resume(ws)
            else:
                await self._send_identify(ws)
        elif op == 0 and isinstance(event_type, str):
            if event_type == "READY":
                if isinstance(data, dict):
                    self._session_id = str(data.get("session_id") or "") or None
                logger.info("[%s] READY session_id=%s", self._log_tag, self._session_id)
            elif event_type == "RESUMED":
                logger.info("[%s] session resumed", self._log_tag)
            elif event_type in INBOUND_EVENTS and isinstance(data, dict):
                task = asyncio.create_task(
                    self._dispatch_message(event_type, data),
                    name=f"qqbot-event:{event_type}",
                )
                self._handler_tasks.add(task)
                task.add_done_callback(self._handler_tasks.discard)
        elif op == 11:
            self._last_ack = time.monotonic()
        elif op == 7:
            logger.info("[%s] server requested reconnect (op 7)", self._log_tag)
            self._reconnect_requested = True
        elif op == 9:
            if not data:
                self._session_id = None
                self._last_seq = None
            self._reconnect_requested = True

    async def _send_identify(self, ws: Any) -> None:
        token = await self._ensure_token()
        payload = {
            "op": 2,
            "d": {
                "token": f"QQBot {token}",
                "intents": self.intents,
                "shard": self.shard,
                "properties": {
                    "$os": "Windows" if os.name == "nt" else "linux",
                    "$browser": "beankeeper",
                    "$device": "beankeeper",
                },
            },
        }
        await ws.send(json.dumps(payload, ensure_ascii=False))
        logger.info("[%s] Identify sent", self._log_tag)

    async def _send_resume(self, ws: Any) -> None:
        token = await self._ensure_token()
        payload = {
            "op": 6,
            "d": {
                "token": f"QQBot {token}",
                "session_id": self._session_id,
                "seq": self._last_seq,
            },
        }
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
            logger.info(
                "[%s] Resume sent session_id=%s seq=%s",
                self._log_tag,
                self._session_id,
                self._last_seq,
            )
        except Exception:
            self._session_id = None
            self._last_seq = None
            raise

    async def _heartbeat_loop(self, ws: Any) -> None:
        while not self._stopped and self._ws is ws:
            await asyncio.sleep(self._heartbeat_interval)
            if self._stopped or self._ws is not ws:
                break
            if self._last_ack is not None:
                ack_age = time.monotonic() - self._last_ack
                if ack_age > max(self._heartbeat_interval * 3.0, 60.0):
                    logger.warning(
                        "[%s] heartbeat ACK stale for %.0fs; forcing reconnect",
                        self._log_tag,
                        ack_age,
                    )
                    self._reconnect_requested = True
                    with contextlib.suppress(Exception):
                        await ws.close()
                    break
            try:
                await ws.send(json.dumps({"op": 1, "d": self._last_seq}))
            except Exception as exc:  # noqa: BLE001 - any send failure means reconnect
                logger.debug("[%s] heartbeat send failed: %s", self._log_tag, exc)
                with contextlib.suppress(Exception):
                    await ws.close()
                break

    # ── Inbound event parsing ──────────────────────────────────────────────

    async def _dispatch_message(self, event_type: str, data: dict[str, Any]) -> None:
        try:
            inbound = await self.parse_event(event_type, data, download=True)
            if inbound is None:
                return
            has_image = bool(inbound.reply_context.pop("_qq_has_image", False))
            if inbound.image_bytes is None and not inbound.text and has_image:
                await self.send(
                    OutboundMessage(
                        platform=self.platform,
                        client_id=self.client_id,
                        chat_id=inbound.chat_id,
                        text=IMAGE_REJECTION_TEXT,
                        reply_context=dict(inbound.reply_context),
                    )
                )
                return
            if self._on_event is not None:
                await self._on_event(inbound)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[%s] failed to handle %s", self._log_tag, event_type)

    async def parse_event(
        self,
        event_type: str,
        data: Any,
        *,
        download: bool = True,
    ) -> InboundEvent | None:
        if not isinstance(data, dict) or event_type not in INBOUND_EVENTS:
            return None
        author = data.get("author") if isinstance(data.get("author"), dict) else {}
        if author.get("bot") is True or data.get("bot") is True:
            return None
        message_id = str(data.get("id") or "")
        content = str(data.get("content") or "").strip()

        if event_type == "C2C_MESSAGE_CREATE":
            chat_type = "c2c"
            chat_id = str(author.get("user_openid") or author.get("id") or "")
            sender_id = chat_id
            text = content
        elif event_type == "GROUP_AT_MESSAGE_CREATE":
            chat_type = "group"
            chat_id = str(data.get("group_openid") or "")
            sender_id = str(
                author.get("member_openid") or author.get("user_openid") or author.get("id") or ""
            )
            text = _strip_at_mention(content)
        elif event_type in {"GUILD_MESSAGE_CREATE", "GUILD_AT_MESSAGE_CREATE"}:
            chat_type = "guild"
            chat_id = str(data.get("channel_id") or "")
            sender_id = str(author.get("id") or "")
            text = content
        else:  # DIRECT_MESSAGE_CREATE
            chat_type = "dm"
            chat_id = str(data.get("guild_id") or "")
            sender_id = str(author.get("id") or "")
            text = content

        if not message_id or not chat_id or not sender_id:
            return None

        image_urls: list[str] = []
        attachments = data.get("attachments")
        if isinstance(attachments, list):
            for attachment in attachments:
                if not isinstance(attachment, dict):
                    continue
                content_type = str(attachment.get("content_type") or "").strip().lower()
                url = str(attachment.get("url") or "").strip()
                if url.startswith("//"):
                    url = f"https:{url}"
                if url and content_type.startswith("image/"):
                    image_urls.append(url)

        if not text and not image_urls:
            return None

        image_bytes: bytes | None = None
        if download and image_urls:
            for url in image_urls:
                image_bytes = await self._download_image(url)
                if image_bytes is not None:
                    break

        if chat_id in self._chat_types:
            self._chat_types.pop(chat_id)
        self._chat_types[chat_id] = chat_type
        while len(self._chat_types) > 1000:
            self._chat_types.pop(next(iter(self._chat_types)))
        reply_context: dict[str, Any] = {
            "chat_type": chat_type,
            "message_id": message_id,
        }
        if image_urls:
            reply_context["_qq_has_image"] = True
        return InboundEvent(
            platform=self.platform,
            client_id=self.client_id,
            platform_msg_id=message_id,
            chat_id=chat_id,
            sender_id=sender_id,
            text=text,
            image_bytes=image_bytes,
            reply_context=reply_context,
            received_at=_parse_timestamp(data.get("timestamp")),
        )

    async def _download_image(self, url: str) -> bytes | None:
        if not await is_safe_media_url(url):
            logger.warning("[%s] blocked unsafe media URL", self._log_tag)
            return None
        try:
            token = await self._ensure_token()
        except Exception as exc:  # noqa: BLE001 - attachment failure must not crash intake
            logger.debug("[%s] token refresh before media download failed: %s", self._log_tag, exc)
            return None
        client = self._client_or_create()
        for attempt in range(2):
            try:
                async with client.stream(
                    "GET",
                    url,
                    headers={"Authorization": f"QQBot {token}"},
                    timeout=self.request_timeout,
                    follow_redirects=False,
                ) as response:
                    if response.status_code == 401 and attempt == 0:
                        self._invalidate_token()
                        token = await self._ensure_token()
                        continue
                    if response.status_code >= 400:
                        return None
                    buffer = bytearray()
                    async for chunk in response.aiter_bytes():
                        buffer.extend(chunk)
                        if len(buffer) > self.max_download_bytes:
                            logger.warning("[%s] media download exceeded size limit", self._log_tag)
                            return None
            except Exception as exc:  # noqa: BLE001 - broken attachment must not crash intake
                logger.debug("[%s] image download failed: %s", self._log_tag, exc)
                return None
            if not buffer:
                return None
            return prepare_image(bytes(buffer), self.max_image_bytes)
        return None

    # ── Outbound REST ──────────────────────────────────────────────────────

    async def send(self, msg: OutboundMessage) -> None:
        if not msg.text or not msg.text.strip():
            return
        chat_type = str(
            msg.reply_context.get("chat_type")
            or self._chat_types.get(msg.chat_id)
            or "c2c"
        )
        reply_to = str(msg.reply_context.get("message_id") or "").strip() or None
        try:
            for index, chunk in enumerate(_split_text(msg.text)):
                await self._send_text_chunk(
                    chat_type,
                    msg.chat_id,
                    chunk,
                    reply_to=reply_to if index == 0 else None,
                    seq=self._next_seq(),
                )
        except Exception as exc:  # noqa: BLE001 - outbound failures must not kill the loop
            logger.warning("[%s] send failed for %s: %s", self._log_tag, msg.chat_id, exc)

    async def _send_text_chunk(
        self,
        chat_type: str,
        chat_id: str,
        content: str,
        *,
        reply_to: str | None = None,
        seq: int | None = None,
    ) -> dict[str, Any]:
        target = quote(str(chat_id), safe="")
        if chat_type in {"c2c", "group"}:
            kind = "users" if chat_type == "c2c" else "groups"
            path = f"/v2/{kind}/{target}/messages"
            body: dict[str, Any] = {"msg_seq": seq if seq is not None else self._next_seq()}
            if self.markdown_support:
                body["markdown"] = {"content": content}
                body["msg_type"] = MSG_TYPE_MARKDOWN
            else:
                body["content"] = content
                body["msg_type"] = MSG_TYPE_TEXT
                if reply_to:
                    body["message_reference"] = {"message_id": reply_to}
            if reply_to:
                body["msg_id"] = reply_to
        elif chat_type == "guild":
            path = f"/channels/{target}/messages"
            body = {"content": content}
            if reply_to:
                body["msg_id"] = reply_to
        elif chat_type == "dm":
            path = f"/dms/{target}/messages"
            body = {"content": content}
            if reply_to:
                body["msg_id"] = reply_to
        else:
            raise ValueError(f"unsupported QQ chat_type: {chat_type!r}")
        return await self._api_request("POST", path, body)

    async def stop(self) -> None:
        self._stopped = True
        self._stop_event.set()
        heartbeat = self._heartbeat_task
        self._heartbeat_task = None
        if heartbeat is not None and heartbeat is not asyncio.current_task():
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await heartbeat
        ws = self._ws
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        handlers = list(self._handler_tasks)
        for task in handlers:
            task.cancel()
        if handlers:
            await asyncio.gather(*handlers, return_exceptions=True)
        self._handler_tasks.clear()
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
