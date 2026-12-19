from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from beankeeper.adapters.wecom import WeComAdapter
from beankeeper.harness.llm_client import LLMReply, ToolCall
from beankeeper.models import InboundEvent, LLMUsage

from .conftest import make_draft
from .test_harness_flows import MockLLM, event, make_runtime, trace_records


@pytest.mark.asyncio
async def test_non_finite_amount_is_rejected_as_a_result(project):
    from beankeeper.ledger.service import LedgerService

    settings, members, _ = project
    service = LedgerService(settings.ledger, members)
    draft = make_draft()
    draft.postings[0].amount = Decimal("NaN")
    result = await service.record_transaction(draft, member_id="husband", source="test")
    assert result.status == "invalid"
    assert "finite" in result.message
    assert not settings.ledger.month_path(2026, 12).exists()


@pytest.mark.asyncio
async def test_unbound_sender_gets_binding_hint_without_llm(project):
    llm = MockLLM(drafts=[make_draft()])
    harness = make_runtime(project, llm)
    stranger = InboundEvent(
        platform="telegram",
        client_id="tg_main",
        platform_msg_id="unknown-1",
        chat_id="999",
        sender_id="not-configured",
        text="咖啡 18.5",
        received_at=datetime.now(UTC),
    )
    reply = await harness.handle(stranger)
    assert reply is not None
    assert "未绑定" in reply.text
    assert llm.extract_calls == []
    assert trace_records(project)[-1]["status"] == "unbound"
    harness.close()


@pytest.mark.asyncio
async def test_query_token_budget_forces_tool_free_final_turn(project):
    responses = [
        LLMReply(
            content="",
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="get_monthly_expense_summary",
                    arguments={"year": 2026, "month": 12},
                )
            ],
            usage=LLMUsage(total_tokens=9000),
        ),
        LLMReply(content="基于已取得数据的结论。", usage=LLMUsage(total_tokens=50)),
    ]
    llm = MockLLM(chat_responses=responses)
    harness = make_runtime(project, llm)
    reply = await harness.handle(event("这个月花了多少？"))
    assert "基于已取得数据" in reply.text
    assert llm.chat_calls[0]["tools"] is not None
    assert llm.chat_calls[1]["tools"] is None
    assert "未覆盖" in reply.text or "预算" in reply.text
    harness.close()


@pytest.mark.asyncio
async def test_wecom_encrypted_callback_reaches_event_handler():
    adapter = WeComAdapter(
        "wecom_family",
        {
            "corp_id": "corp-test",
            "token": "callback-token",
            "encoding_aes_key": "YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXoxMjM0NTY",
            "webhook_path": "/webhooks/wecom/test",
        },
    )
    received: list[InboundEvent] = []

    async def on_event(inbound: InboundEvent) -> None:
        received.append(inbound)

    adapter._on_event = on_event
    assert adapter.crypto is not None
    plaintext = (
        "<xml><ToUserName>corp-test</ToUserName><FromUserName>WangSi</FromUserName>"
        "<CreateTime>1766000000</CreateTime><MsgType>text</MsgType>"
        "<Content>微信 20 买水果</Content><MsgId>998</MsgId></xml>"
    )
    encrypted = adapter.crypto.encrypt(plaintext)
    timestamp, nonce = "1766000000", "nonce"
    signature = adapter.crypto.signature(timestamp, nonce, encrypted)
    body = f"<xml><Encrypt>{encrypted}</Encrypt></xml>"
    transport = httpx.ASGITransport(app=adapter.build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/webhooks/wecom/test",
            params={
                "msg_signature": signature,
                "timestamp": timestamp,
                "nonce": nonce,
            },
            content=body.encode("utf-8"),
            headers={"content-type": "application/xml"},
        )
    assert response.status_code == 200, response.text
    assert response.text == "success"
    assert len(received) == 1
    assert received[0].text == "微信 20 买水果"
    assert received[0].sender_id == "WangSi"


@pytest.mark.asyncio
async def test_slow_query_respects_deadline(project):
    settings, _, _ = project
    settings.budgets.query_deadline = 0.05

    class SlowLLM(MockLLM):
        async def chat(self, messages, tools=None, *, model=None):
            self.chat_calls.append({"messages": messages, "tools": tools, "model": model})
            await asyncio.sleep(1)
            return LLMReply(content="late")

    harness = make_runtime(project, SlowLLM())
    reply = await harness.handle(event("这个月花了多少？"))
    assert "时限" in reply.text
    assert trace_records(project)[-1]["status"] == "budget_exhausted"
    harness.close()
