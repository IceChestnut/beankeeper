"""Enterprise WeChat (WeCom) self-built app webhook adapter.

Implements the encrypted callback handshake, XML message parsing, media
download, and proactive text push. The HTTP server is owned by the adapter so
several instances can run on separately configured ports.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import struct
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import Request

from beankeeper.config import ConfigError, MembersConfig
from beankeeper.models import InboundEvent, OutboundMessage

from .base import BaseChannelAdapter, EventHandler
from .media import prepare_image

logger = logging.getLogger(__name__)


class WeComCryptoError(ValueError):
    pass


class WeComCrypto:
    """WeCom's WXBizMsgCrypt-compatible AES-CBC envelope."""

    def __init__(self, token: str, encoding_aes_key: str, corp_id: str):
        self.token = token
        self.corp_id = corp_id
        try:
            self.key = base64.b64decode(encoding_aes_key.rstrip("=") + "=")
        except Exception as exc:
            raise WeComCryptoError("encoding_aes_key is not valid base64") from exc
        if len(self.key) != 32:
            raise WeComCryptoError("encoding_aes_key must decode to 32 bytes")
        self.iv = self.key[:16]

    def signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        raw = "".join(sorted([self.token, timestamp, nonce, encrypt]))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def verify(self, signature: str, timestamp: str, nonce: str, encrypt: str) -> bool:
        return hmac.compare_digest(self.signature(timestamp, nonce, encrypt), signature)

    def decrypt(self, encrypt: str) -> str:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        try:
            ciphertext = base64.b64decode(encrypt)
            decryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).decryptor()
            plain = decryptor.update(ciphertext) + decryptor.finalize()
        except Exception as exc:
            raise WeComCryptoError("failed to decrypt callback payload") from exc
        pad = plain[-1]
        if pad < 1 or pad > 32:
            raise WeComCryptoError("invalid PKCS#7 padding")
        plain = plain[:-pad]
        if len(plain) < 20:
            raise WeComCryptoError("decrypted payload is too short")
        message_length = struct.unpack("!I", plain[16:20])[0]
        message = plain[20 : 20 + message_length].decode("utf-8")
        corp_id = plain[20 + message_length :].decode("utf-8")
        if corp_id != self.corp_id:
            raise WeComCryptoError("corp_id does not match")
        return message

    def encrypt(self, message: str) -> str:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        random_bytes = os.urandom(16)
        message_bytes = message.encode("utf-8")
        raw = (
            random_bytes
            + struct.pack("!I", len(message_bytes))
            + message_bytes
            + self.corp_id.encode("utf-8")
        )
        pad = 32 - (len(raw) % 32)
        raw += bytes([pad]) * pad
        encryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).encryptor()
        ciphertext = encryptor.update(raw) + encryptor.finalize()
        return base64.b64encode(ciphertext).decode("ascii")


class WeComAdapter(BaseChannelAdapter):
    platform = "wecom"

    def __init__(
        self,
        client_id: str,
        config: dict[str, Any],
        *,
        members: MembersConfig | None = None,
    ):
        super().__init__(client_id, config)
        self.members = members
        self.corp_id = str(config.get("corp_id", ""))
        self.agent_id = str(config.get("agent_id", ""))
        self.secret = str(config.get("secret", ""))
        self.token = str(config.get("token", ""))
        self.encoding_aes_key = str(config.get("encoding_aes_key", ""))
        self.webhook_path = str(
            config.get("webhook_path", f"/webhooks/wecom/{self.client_id}")
        )
        self.host = str(config.get("host", "127.0.0.1"))
        self.port = int(config.get("port", 8080))
        self.max_image_bytes = int(config.get("max_image_bytes", 5 * 1024 * 1024))
        self.allow_plaintext = bool(config.get("allow_plaintext", False))
        self._on_event: EventHandler | None = None
        self._server = None
        self._stopped = False
        self._http: httpx.AsyncClient | None = None
        self._access_token: str | None = None
        self._access_token_expires = 0.0
        self.crypto: WeComCrypto | None = None
        if self.token and self.encoding_aes_key and self.corp_id:
            self.crypto = WeComCrypto(self.token, self.encoding_aes_key, self.corp_id)
        elif not self.allow_plaintext:
            self.crypto = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0)
        return self._http

    async def start(self, on_event: EventHandler) -> None:
        if not self.crypto and not self.allow_plaintext:
            raise ConfigError(
                f"wecom adapter {self.client_id}: token/encoding_aes_key/corp_id are required"
            )
        self._on_event = on_event
        try:
            import uvicorn
        except ImportError as exc:  # pragma: no cover
            raise ConfigError("wecom adapter requires uvicorn") from exc
        config = uvicorn.Config(
            self.build_app(),
            host=self.host,
            port=self.port,
            log_level="warning",
        )
        self._server = uvicorn.Server(config)
        await self._server.serve()

    def build_app(self):
        from fastapi import FastAPI, HTTPException, Query
        from fastapi.responses import PlainTextResponse

        app = FastAPI(title=f"beankeeper-wecom-{self.client_id}")

        @app.get(self.webhook_path)
        async def verify(
            msg_signature: str = Query(default=""),
            timestamp: str = Query(default=""),
            nonce: str = Query(default=""),
            echostr: str = Query(default=""),
        ):
            if self.crypto is not None:
                if not self.crypto.verify(msg_signature, timestamp, nonce, echostr):
                    raise HTTPException(status_code=403, detail="invalid signature")
                try:
                    plain = self.crypto.decrypt(echostr)
                except WeComCryptoError as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from exc
                return PlainTextResponse(plain)
            if not self.allow_plaintext:
                raise HTTPException(status_code=403, detail="crypto is not configured")
            return PlainTextResponse(echostr)

        @app.post(self.webhook_path)
        async def callback(
            request: Request,
            msg_signature: str = Query(default=""),
            timestamp: str = Query(default=""),
            nonce: str = Query(default=""),
        ):
            body = await request.body()
            try:
                plaintext = self._decode_callback(body, msg_signature, timestamp, nonce)
            except (WeComCryptoError, ET.ParseError, UnicodeDecodeError) as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            event = self.parse_xml(plaintext)
            if event is not None and self._on_event is not None:
                if event.reply_context.get("media_id"):
                    event = await self.hydrate_image(event)
                    if event.image_bytes is None and not event.text:
                        await self.send(
                            OutboundMessage(
                                platform=self.platform,
                                client_id=self.client_id,
                                chat_id=event.chat_id,
                                text="图片超过大小限制或下载失败，请压缩后重发。",
                            )
                        )
                        return PlainTextResponse("success")
                await self._on_event(event)
            return PlainTextResponse("success")

        return app

    def _decode_callback(
        self, body: bytes, signature: str, timestamp: str, nonce: str
    ) -> str:
        root = ET.fromstring(body.decode("utf-8"))
        encrypt = root.findtext("Encrypt")
        if encrypt:
            if self.crypto is None:
                raise WeComCryptoError("encrypted callback but crypto is not configured")
            if not self.crypto.verify(signature, timestamp, nonce, encrypt):
                raise WeComCryptoError("invalid callback signature")
            return self.crypto.decrypt(encrypt)
        if not self.allow_plaintext:
            raise WeComCryptoError("plaintext callback is disabled")
        return body.decode("utf-8")

    def parse_xml(self, xml_text: str) -> InboundEvent | None:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return None
        msg_type = root.findtext("MsgType") or ""
        if msg_type not in {"text", "image"}:
            return None
        sender = root.findtext("FromUserName") or ""
        text = root.findtext("Content") or ""
        msg_id = root.findtext("MsgId") or f"wecom_{int(time.time() * 1000)}"
        create_time = int(root.findtext("CreateTime") or time.time())
        return InboundEvent(
            platform=self.platform,
            client_id=self.client_id,
            platform_msg_id=msg_id,
            chat_id=sender,
            sender_id=sender,
            text=text,
            image_bytes=None,
            reply_context={
                "media_id": root.findtext("MediaId") or "",
                "msg_type": msg_type,
            },
            received_at=datetime.fromtimestamp(create_time, tz=UTC),
        )

    async def hydrate_image(self, event: InboundEvent) -> InboundEvent:
        media_id = event.reply_context.get("media_id")
        if not media_id:
            return event
        token = await self._get_access_token()
        if not token:
            return event
        try:
            response = await self._client().get(
                "https://qyapi.weixin.qq.com/cgi-bin/media/get",
                params={"access_token": token, "media_id": media_id},
            )
            response.raise_for_status()
            event.image_bytes = prepare_image(response.content, self.max_image_bytes)
        except Exception:  # noqa: BLE001
            event.image_bytes = None
        return event

    async def _get_access_token(self) -> str | None:
        if self._access_token and time.monotonic() < self._access_token_expires:
            return self._access_token
        try:
            response = await self._client().get(
                "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
                params={"corpid": self.corp_id, "corpsecret": self.secret},
            )
            response.raise_for_status()
            payload = response.json()
            token = payload.get("access_token")
            if token:
                self._access_token = str(token)
                self._access_token_expires = time.monotonic() + int(payload.get("expires_in", 7200)) - 120
                return self._access_token
        except Exception:  # noqa: BLE001
            logger.warning("wecom access token request failed for %s", self.client_id)
        return None

    async def send(self, msg: OutboundMessage) -> None:
        token = await self._get_access_token()
        if not token:
            return
        payload = {
            "touser": msg.chat_id,
            "msgtype": "text",
            "agentid": int(self.agent_id) if self.agent_id.isdigit() else self.agent_id,
            "text": {"content": msg.text},
            "safe": 0,
        }
        try:
            response = await self._client().post(
                "https://qyapi.weixin.qq.com/cgi-bin/message/send",
                params={"access_token": token},
                json=payload,
            )
            response.raise_for_status()
        except Exception:  # noqa: BLE001
            logger.warning("wecom send failed for %s", msg.chat_id)

    async def stop(self) -> None:
        self._stopped = True
        if self._server is not None:
            self._server.should_exit = True
        if self._http is not None:
            await self._http.aclose()
            self._http = None
