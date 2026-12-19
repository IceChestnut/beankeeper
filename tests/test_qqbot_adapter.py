from __future__ import annotations

import asyncio
import json
import random
import time
from io import BytesIO
from typing import Any

import httpx
import pytest
from PIL import Image

from beankeeper.adapters import qqbot as qqbot_module
from beankeeper.adapters.qqbot import (
    DEFAULT_INTENTS,
    IMAGE_REJECTION_TEXT,
    QQBotAdapter,
    QQBotAPIError,
    is_safe_media_url,
)
from beankeeper.config import AdapterConfig, ConfigError, IdentityConfig
from beankeeper.models import InboundEvent, OutboundMessage

from .conftest import make_draft
from .test_harness_flows import MockLLM, make_runtime, trace_records


def make_adapter(**overrides: Any) -> QQBotAdapter:
    config: dict[str, Any] = {
        "app_id": "1024",
        "client_secret": "secret",
        "api_base": "https://api.example.test",
        "token_url": "https://token.example.test/app/getAppAccessToken",
        **overrides,
    }
    return QQBotAdapter("qq_family", config)


def tag_token(adapter: QQBotAdapter, token: str = "tok-cached") -> None:
    adapter._access_token = token
    adapter._token_expires_at = time.time() + 7200


async def wait_until(predicate, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition was not reached before timeout")
        await asyncio.sleep(0.01)


class FakeWebSocket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def recv(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, BaseException):
            raise item
        return str(item)

    async def send(self, raw: str) -> None:
        if self.closed:
            raise RuntimeError("socket is closed")
        self.sent.append(json.loads(raw))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self.closed:
            self.closed = True
            await self.incoming.put(RuntimeError("socket closed"))


@pytest.mark.asyncio
async def test_qqbot_parses_c2c_group_guild_and_direct_events():
    adapter = make_adapter()
    timestamp = "2026-12-18T23:00:00+08:00"
    attachment = [
        {"content_type": "image/png", "url": "https://multimedia.qq.com/receipt.png"}
    ]

    c2c = await adapter.parse_event(
        "C2C_MESSAGE_CREATE",
        {
            "id": "m-c2c",
            "author": {"user_openid": "OPENID_A"},
            "content": " 咖啡 18.5 ",
            "timestamp": timestamp,
            "attachments": attachment,
        },
        download=False,
    )
    assert c2c is not None
    assert c2c.platform == "qqbot"
    assert c2c.client_id == "qq_family"
    assert c2c.platform_msg_id == "m-c2c"
    assert c2c.chat_id == c2c.sender_id == "OPENID_A"
    assert c2c.text == "咖啡 18.5"
    assert c2c.image_bytes is None
    assert c2c.reply_context["chat_type"] == "c2c"
    assert c2c.reply_context["message_id"] == "m-c2c"
    assert c2c.reply_context["_qq_has_image"] is True
    assert c2c.received_at.isoformat() == "2026-12-18T15:00:00+00:00"

    group = await adapter.parse_event(
        "GROUP_AT_MESSAGE_CREATE",
        {
            "id": "m-group",
            "group_openid": "GROUP_A",
            "author": {"member_openid": "MEMBER_A"},
            "content": "@记账机器人 买菜 30",
            "timestamp": 1766100000000,
        },
        download=False,
    )
    assert group is not None
    assert group.chat_id == "GROUP_A"
    assert group.sender_id == "MEMBER_A"
    assert group.text == "买菜 30"
    assert group.reply_context["chat_type"] == "group"
    assert group.received_at.tzinfo is not None

    guild = await adapter.parse_event(
        "GUILD_MESSAGE_CREATE",
        {
            "id": "m-guild",
            "channel_id": "CHANNEL_A",
            "author": {"id": "GUILD_USER_A"},
            "content": "打车 25",
            "timestamp": timestamp,
        },
        download=False,
    )
    assert guild is not None
    assert guild.chat_id == "CHANNEL_A"
    assert guild.sender_id == "GUILD_USER_A"
    assert guild.reply_context["chat_type"] == "guild"

    direct = await adapter.parse_event(
        "DIRECT_MESSAGE_CREATE",
        {
            "id": "m-dm",
            "guild_id": "GUILD_DM_A",
            "author": {"id": "GUILD_USER_A"},
            "content": "午饭 40",
            "timestamp": timestamp,
        },
        download=False,
    )
    assert direct is not None
    assert direct.chat_id == "GUILD_DM_A"
    assert direct.text == "午饭 40"
    assert direct.reply_context["chat_type"] == "dm"

    bot = await adapter.parse_event(
        "GUILD_MESSAGE_CREATE",
        {
            "id": "m-bot",
            "channel_id": "CHANNEL_A",
            "author": {"id": "BOT", "bot": True},
            "content": "ignore me",
        },
        download=False,
    )
    assert bot is None
    assert await adapter.parse_event("C2C_MESSAGE_CREATE", {"content": "missing id"}) is None
    assert await adapter.parse_event("UNKNOWN_EVENT", {"id": "1"}) is None


@pytest.mark.asyncio
async def test_qqbot_gateway_identifies_receives_message_and_replies(monkeypatch):
    adapter = make_adapter()
    adapter._access_token = None
    adapter._token_expires_at = 0.0
    fake_ws = FakeWebSocket()
    connected = asyncio.Event()
    http_requests: list[httpx.Request] = []

    async def fake_ws_connect(url: str, **kwargs: Any) -> FakeWebSocket:
        assert url == "wss://gateway.example.test/websocket"
        assert kwargs["open_timeout"] == 20.0
        connected.set()
        return fake_ws

    monkeypatch.setattr(qqbot_module, "ws_connect", fake_ws_connect)

    def handler(request: httpx.Request) -> httpx.Response:
        http_requests.append(request)
        if str(request.url.host) == "token.example.test":
            return httpx.Response(
                200, json={"access_token": "tok-gateway", "expires_in": 7200}
            )
        if request.url.path == "/gateway":
            assert request.headers["Authorization"] == "QQBot tok-gateway"
            return httpx.Response(200, json={"url": "wss://gateway.example.test/websocket"})
        if request.url.path == "/v2/users/OPENID_A/messages":
            assert request.headers["Authorization"] == "QQBot tok-gateway"
            return httpx.Response(200, json={"id": "sent-1", "timestamp": "1766100000000"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    received: list[InboundEvent] = []

    async def on_event(event: InboundEvent) -> None:
        received.append(event)

    start_task = asyncio.create_task(adapter.start(on_event))
    try:
        await asyncio.wait_for(connected.wait(), timeout=3.0)
        await fake_ws.incoming.put(
            json.dumps({"op": 10, "d": {"heartbeat_interval": 30000}})
        )
        await wait_until(lambda: len(fake_ws.sent) >= 1)
        identify = fake_ws.sent[0]
        assert identify["op"] == 2
        assert identify["d"]["token"] == "QQBot tok-gateway"
        assert identify["d"]["intents"] == DEFAULT_INTENTS
        assert identify["d"]["shard"] == [0, 1]
        assert identify["d"]["properties"]["$browser"] == "beankeeper"

        await fake_ws.incoming.put(
            json.dumps({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "sess-1"}})
        )
        await wait_until(lambda: adapter._session_id == "sess-1")
        await fake_ws.incoming.put(
            json.dumps(
                {
                    "op": 0,
                    "s": 2,
                    "t": "C2C_MESSAGE_CREATE",
                    "d": {
                        "id": "in-1",
                        "author": {"user_openid": "OPENID_A"},
                        "content": "咖啡 18.5",
                        "timestamp": "2026-12-18T23:00:00+08:00",
                    },
                }
            )
        )
        await wait_until(lambda: len(received) == 1)
        assert received[0].platform_msg_id == "in-1"
        assert received[0].text == "咖啡 18.5"
        assert adapter._last_seq == 2

        reply = OutboundMessage(
            platform="qqbot",
            client_id="qq_family",
            chat_id=received[0].chat_id,
            text="已记账",
            reply_context=received[0].reply_context,
        )
        await adapter.send(reply)
        posted = [
            request
            for request in http_requests
            if request.url.path == "/v2/users/OPENID_A/messages"
        ]
        assert len(posted) == 1
        body = json.loads(posted[0].content)
        assert body["markdown"] == {"content": "已记账"}
        assert body["msg_type"] == 2
        assert body["msg_id"] == "in-1"
        assert isinstance(body["msg_seq"], int)
        token_requests = [
            request
            for request in http_requests
            if str(request.url.host) == "token.example.test"
        ]
        assert len(token_requests) == 1
    finally:
        await adapter.stop()
        await asyncio.wait_for(start_task, timeout=3.0)

    assert fake_ws.closed is True
    assert adapter._client is None


@pytest.mark.asyncio
async def test_qqbot_hello_resumes_existing_session_and_ack_updates():
    adapter = make_adapter()
    tag_token(adapter, "tok-resume")
    ws = FakeWebSocket()
    adapter._session_id = "sess-existing"
    adapter._last_seq = 7

    await adapter._handle_payload(
        {"op": 10, "d": {"heartbeat_interval": 10000}}, ws
    )
    assert adapter._heartbeat_interval == 8.0
    assert adapter._last_ack is not None
    assert len(ws.sent) == 1
    resume = ws.sent[0]
    assert resume["op"] == 6
    assert resume["d"] == {
        "token": "QQBot tok-resume",
        "session_id": "sess-existing",
        "seq": 7,
    }

    adapter._last_ack = 0.0
    await adapter._handle_payload({"op": 11}, ws)
    assert adapter._last_ack > 0.0

    await adapter._handle_payload({"op": 9, "d": False}, ws)
    assert adapter._session_id is None
    assert adapter._last_seq is None
    assert adapter._reconnect_requested is True


@pytest.mark.asyncio
async def test_qqbot_send_chunks_and_routes_chat_types():
    adapter = make_adapter()
    tag_token(adapter)
    adapter.markdown_support = False
    posted: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            posted.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"id": "out"})
        raise AssertionError(f"unexpected request: {request.url}")

    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await adapter.send(
            OutboundMessage(
                platform="qqbot",
                client_id="qq_family",
                chat_id="GROUP_A",
                text="a" * 4000 + "b" * 500,
                reply_context={"chat_type": "group", "message_id": "gm-1"},
            )
        )
        assert [path for path, _ in posted] == [
            "/v2/groups/GROUP_A/messages",
            "/v2/groups/GROUP_A/messages",
        ]
        first, second = (body for _, body in posted)
        assert first["content"] == "a" * 4000
        assert second["content"] == "b" * 500
        assert first["msg_type"] == second["msg_type"] == 0
        assert first["msg_id"] == "gm-1"
        assert first["message_reference"] == {"message_id": "gm-1"}
        # Only the first chunk is a passive reply; follow-ups are plain sends.
        assert "msg_id" not in second
        assert "message_reference" not in second
        assert first["msg_seq"] != second["msg_seq"]
        assert "markdown" not in first

        posted.clear()
        adapter.markdown_support = True
        await adapter.send(
            OutboundMessage(
                platform="qqbot",
                client_id="qq_family",
                chat_id="OPENID_B",
                text="**已记账**",
                reply_context={"chat_type": "c2c", "message_id": "cm-1"},
            )
        )
        path, body = posted[-1]
        assert path == "/v2/users/OPENID_B/messages"
        assert body["markdown"] == {"content": "**已记账**"}
        assert body["msg_type"] == 2
        assert body["msg_id"] == "cm-1"
        assert "message_reference" not in body

        await adapter.send(
            OutboundMessage(
                platform="qqbot",
                client_id="qq_family",
                chat_id="CHANNEL_1",
                text="频道回复",
                reply_context={"chat_type": "guild", "message_id": "g1"},
            )
        )
        await adapter.send(
            OutboundMessage(
                platform="qqbot",
                client_id="qq_family",
                chat_id="GUILD_1",
                text="私信回复",
                reply_context={"chat_type": "dm", "message_id": "d1"},
            )
        )
        assert posted[-2] == ("/channels/CHANNEL_1/messages", {"content": "频道回复", "msg_id": "g1"})
        assert posted[-1] == ("/dms/GUILD_1/messages", {"content": "私信回复", "msg_id": "d1"})
    finally:
        await adapter.stop()


@pytest.mark.asyncio
async def test_qqbot_token_retry_and_structured_api_error():
    adapter = make_adapter()
    token_calls = 0
    api_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, api_calls
        if str(request.url.host) == "token.example.test":
            token_calls += 1
            return httpx.Response(
                200, json={"access_token": f"tok-{token_calls}", "expires_in": 7200}
            )
        api_calls += 1
        if api_calls == 1:
            return httpx.Response(401, json={"message": "token expired"})
        if request.url.path == "/bad":
            return httpx.Response(
                400,
                json={"code": 11253, "err_code": 22009, "message": "no permission"},
            )
        assert request.headers["Authorization"] == "QQBot tok-2"
        return httpx.Response(200, json={"ok": True})

    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        assert await adapter._api_request("GET", "/refresh") == {"ok": True}
        assert token_calls == 2
        assert api_calls == 2
        with pytest.raises(QQBotAPIError) as caught:
            await adapter._api_request("POST", "/bad", {"x": 1})
        assert caught.value.status_code == 400
        assert caught.value.code == 11253
        assert caught.value.err_code == 22009
        assert "11253" in str(caught.value)
    finally:
        await adapter.stop()


@pytest.mark.asyncio
async def test_qqbot_image_download_auth_and_unsafe_rejection():
    adapter = make_adapter()
    tag_token(adapter, "tok-image")
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    png = buffer.getvalue()
    downloaded: list[httpx.Request] = []
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "93.184.216.34":
            downloaded.append(request)
            return httpx.Response(200, content=png, headers={"content-type": "image/png"})
        if request.url.path.endswith("/messages"):
            posted.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "notice"})
        raise AssertionError(f"unexpected request: {request.url}")

    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    image_event = await adapter.parse_event(
        "C2C_MESSAGE_CREATE",
        {
            "id": "img-1",
            "author": {"user_openid": "OPENID_A"},
            "content": "",
            "timestamp": "2026-12-18T23:00:00+08:00",
            "attachments": [
                {"content_type": "image/png", "url": "https://93.184.216.34/receipt.png"}
            ],
        },
    )
    assert image_event is not None
    assert image_event.image_bytes == png
    assert len(downloaded) == 1
    assert downloaded[0].headers["Authorization"] == "QQBot tok-image"

    received: list[InboundEvent] = []

    async def on_event(event: InboundEvent) -> None:
        received.append(event)

    adapter._on_event = on_event
    try:
        await adapter._dispatch_message(
            "C2C_MESSAGE_CREATE",
            {
                "id": "img-blocked",
                "author": {"user_openid": "OPENID_B"},
                "content": "",
                "timestamp": "2026-12-18T23:00:00+08:00",
                "attachments": [
                    {"content_type": "image/png", "url": "http://127.0.0.1/secret.png"}
                ],
            },
        )
        assert received == []
        assert len(posted) == 1
        assert posted[0]["markdown"] == {"content": IMAGE_REJECTION_TEXT}
        assert posted[0]["msg_id"] == "img-blocked"
    finally:
        await adapter.stop()

    assert await is_safe_media_url("https://93.184.216.34/receipt.png")
    for unsafe in (
        "http://127.0.0.1/secret.png",
        "http://localhost/secret.png",
        "http://[::1]/secret.png",
        "http://10.0.0.5/a.png",
        "http://169.254.169.254/latest/meta-data",
        "file:///C:/Windows/win.ini",
        "https://user:pass@93.184.216.34/a.png",
    ):
        assert not await is_safe_media_url(unsafe), unsafe


@pytest.mark.asyncio
async def test_qqbot_event_flows_through_harness_to_rest_reply(project):
    settings, members, _ = project
    members.members["husband"].identities.append(
        IdentityConfig(platform="qqbot", client_id="qq_family", sender_id="OPENID_A")
    )
    llm = MockLLM(drafts=[make_draft()])
    harness = make_runtime(project, llm)
    adapter = make_adapter()
    tag_token(adapter, "tok-harness")
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            posted.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "reply-1"})
        raise AssertionError(f"unexpected request: {request.url}")

    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def on_event(event: InboundEvent) -> None:
        reply = await harness.handle(event)
        if reply is not None:
            await adapter.send(reply)

    adapter._on_event = on_event
    try:
        await adapter._dispatch_message(
            "C2C_MESSAGE_CREATE",
            {
                "id": "qq-msg-1",
                "author": {"user_openid": "OPENID_A"},
                "content": "咖啡 18.5",
                "timestamp": "2026-12-18T23:00:00+08:00",
            },
        )
        ledger_text = settings.ledger.month_path(2026, 12).read_text(encoding="utf-8")
        assert ledger_text.count("tx_id:") == 1
        assert 'member: "husband"' in ledger_text
        assert 'source: "qqbot:qq_family"' in ledger_text
        assert posted and "已记账" in posted[0]["markdown"]["content"]
        assert posted[0]["msg_id"] == "qq-msg-1"
        trace = trace_records(project)[-1]
        assert trace["platform"] == "qqbot"
        assert trace["member_id"] == "husband"
        assert trace["status"] == "recorded"
        assert len(llm.extract_calls) == 1
    finally:
        await adapter.stop()
        harness.close()


@pytest.mark.asyncio
async def test_qqbot_requires_credentials_and_factory_builds_adapter(project):
    settings, members, _ = project
    adapter = QQBotAdapter("qq_family", {"app_id": "1024", "client_secret": ""})
    with pytest.raises(ConfigError):
        await adapter.start(lambda event: asyncio.sleep(0))
    await adapter.stop()

    from beankeeper.main import create_adapter

    built = create_adapter(
        AdapterConfig(
            type="qqbot",
            client_id="qq_family",
            app_id="1024",
            client_secret="secret",
            markdown_support=False,
        ),
        settings,
        members,
    )
    assert isinstance(built, QQBotAdapter)
    assert built.key == ("qqbot", "qq_family")
    assert built.platform == "qqbot"
    assert built.markdown_support is False
    await built.stop()


@pytest.mark.asyncio
async def test_qqbot_compresses_large_receipt_images():
    adapter = make_adapter(max_image_bytes=20_000)
    tag_token(adapter, "tok-compress")
    buffer = BytesIO()
    noise = random.Random(7).randbytes(256 * 256 * 3)
    Image.frombytes("RGB", (256, 256), noise).save(buffer, format="PNG")
    png = buffer.getvalue()
    assert len(png) > 20_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=png, headers={"content-type": "image/png"})

    adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        event = await adapter.parse_event(
            "C2C_MESSAGE_CREATE",
            {
                "id": "img-compress",
                "author": {"user_openid": "OPENID_A"},
                "content": "小票",
                "attachments": [
                    {"content_type": "image/png", "url": "https://93.184.216.34/big.png"}
                ],
            },
        )
        assert event is not None
        assert event.image_bytes is not None
        assert event.image_bytes != png
        assert len(event.image_bytes) <= 20_000
        with Image.open(BytesIO(event.image_bytes)) as image:
            assert image.format == "JPEG"
    finally:
        await adapter.stop()
