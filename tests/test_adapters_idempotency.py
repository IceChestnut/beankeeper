from __future__ import annotations

import base64
import os
from io import BytesIO

import pytest

from beankeeper.adapters.base import AdapterPool, BaseChannelAdapter
from beankeeper.adapters.media import prepare_image
from beankeeper.adapters.telegram import TelegramAdapter
from beankeeper.adapters.wecom import WeComAdapter, WeComCrypto
from beankeeper.adapters.weixin_ilink import WeixinILinkAdapter
from beankeeper.models import InboundEvent, OutboundMessage

from .conftest import make_draft
from .test_harness_flows import MockLLM, event, make_runtime, trace_records


@pytest.mark.asyncio
async def test_same_sentence_from_two_platforms_uses_each_members_account(project):
    husband = make_draft(
        amount="20.00",
        account="Expenses:Food:Groceries",
        payment="Assets:Husband:WeChat",
        payee="水果店",
    )
    wife = make_draft(
        amount="20.00",
        account="Expenses:Food:Groceries",
        payment="Assets:Wife:WeChat",
        payee="水果店",
    )
    llm = MockLLM(drafts=[husband, wife])
    harness = make_runtime(project, llm)
    telegram_event = InboundEvent(
        platform="telegram",
        client_id="tg_main",
        platform_msg_id="tg-1",
        chat_id="100",
        sender_id="123456789",
        text="微信花了 20 买水果",
        received_at=event("x").received_at,
    )
    wecom_event = InboundEvent(
        platform="wecom",
        client_id="wecom_family",
        platform_msg_id="wecom-1",
        chat_id="WangSi",
        sender_id="WangSi",
        text="微信花了 20 买水果",
        received_at=event("x").received_at,
    )
    first = await harness.handle(telegram_event)
    second = await harness.handle(wecom_event)
    assert "已记账" in first.text
    assert "已记账" in second.text
    settings, _, _ = project
    text = settings.ledger.month_path(2026, 12).read_text(encoding="utf-8")
    assert "Assets:Husband:WeChat" in text
    assert "Assets:Wife:WeChat" in text
    records = trace_records(project)
    assert {row["member_id"] for row in records} == {"husband", "wife"}
    harness.close()


@pytest.mark.asyncio
async def test_platform_replay_only_records_once(project):
    llm = MockLLM(drafts=[make_draft()])
    harness = make_runtime(project, llm)
    replay = InboundEvent(
        platform="telegram",
        client_id="tg_main",
        platform_msg_id="replay-42",
        chat_id="100",
        sender_id="123456789",
        text="咖啡 18.5",
        received_at=event("x").received_at,
    )
    assert await harness.handle(replay) is not None
    assert await harness.handle(replay) is None
    assert len(llm.extract_calls) == 1
    settings, _, _ = project
    text = settings.ledger.month_path(2026, 12).read_text(encoding="utf-8")
    assert text.count("tx_id:") == 1
    assert trace_records(project)[-1]["status"] == "duplicate"
    harness.close()


def test_telegram_parse_update_marks_photo_for_download():
    adapter = TelegramAdapter("tg_main", {"token": "x"})
    parsed = adapter.parse_update(
        {
            "update_id": 1,
            "message": {
                "message_id": 7,
                "date": 1766000000,
                "chat": {"id": 100},
                "from": {"id": 123456789},
                "caption": "小票",
                "photo": [{"file_id": "small"}, {"file_id": "large"}],
            },
        }
    )
    assert parsed is not None
    assert parsed.image_bytes is None
    assert parsed.reply_context["photo_file_id"] == "large"
    assert parsed.platform_msg_id == "100:7"


def test_wecom_crypto_roundtrip_and_signature():
    key = base64.b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    crypto = WeComCrypto("callback-token", key, "corp-123")
    payload = "<xml><Content>微信 20</Content></xml>"
    encrypted = crypto.encrypt(payload)
    assert crypto.decrypt(encrypted) == payload
    signature = crypto.signature("1700000000", "nonce", encrypted)
    assert crypto.verify(signature, "1700000000", "nonce", encrypted)
    assert not crypto.verify("bad", "1700000000", "nonce", encrypted)


def test_wecom_parse_xml_plaintext_for_local_development():
    adapter = WeComAdapter(
        "wecom_family",
        {"allow_plaintext": True},
    )
    parsed = adapter.parse_xml(
        """
        <xml>
          <ToUserName>corp</ToUserName>
          <FromUserName>WangSi</FromUserName>
          <CreateTime>1766000000</CreateTime>
          <MsgType>text</MsgType>
          <Content>微信 20 买水果</Content>
          <MsgId>998</MsgId>
        </xml>
        """
    )
    assert parsed is not None
    assert parsed.sender_id == "WangSi"
    assert parsed.platform_msg_id == "998"
    assert parsed.text == "微信 20 买水果"


@pytest.mark.asyncio
async def test_weixin_ilink_parse_message():
    adapter = WeixinILinkAdapter(
        "ilink_wife",
        {"base_url": "http://127.0.0.1:1", "token": "x"},
    )
    parsed = await adapter.parse_message(
        {
            "msg_id": "wx-1",
            "from": "wxid_xxx",
            "chat_id": "wxid_xxx",
            "text": "支付宝 35 买菜",
            "context_token": "ctx",
        }
    )
    assert parsed is not None
    assert parsed.platform_msg_id == "wx-1"
    assert parsed.sender_id == "wxid_xxx"
    assert parsed.reply_context["context_token"] == "ctx"


def test_large_image_is_compressed_or_rejected():
    from PIL import Image

    image = Image.frombytes("RGB", (1800, 1800), os.urandom(1800 * 1800 * 3))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    original = buffer.getvalue()
    compressed = prepare_image(original, max_bytes=200_000)
    assert compressed is not None
    assert len(compressed) <= 200_000
    assert prepare_image(b"not an image", max_bytes=10) is None
    assert prepare_image(b"not an image either", max_bytes=1000) is None


class _FakeAdapter(BaseChannelAdapter):
    def __init__(self, platform, client_id):
        super().__init__(client_id, {})
        self.platform = platform
        self.sent: list[OutboundMessage] = []

    async def start(self, on_event):
        return None

    async def stop(self):
        return None

    async def send(self, msg):
        self.sent.append(msg)


@pytest.mark.asyncio
async def test_adapter_pool_routes_to_exact_client():
    pool = AdapterPool()
    first = _FakeAdapter("telegram", "tg_a")
    second = _FakeAdapter("telegram", "tg_b")
    pool.register(first)
    pool.register(second)
    await pool.send(OutboundMessage(platform="telegram", client_id="tg_b", chat_id="1", text="hi"))
    assert first.sent == []
    assert len(second.sent) == 1
