from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest

from beankeeper.harness.core import build_harness
from beankeeper.harness.llm_client import LLMReply, ToolCall
from beankeeper.models import LLMUsage, TransactionDraft

from .conftest import make_draft


class MockLLM:
    def __init__(self, drafts=None, chat_responses=None):
        self.drafts = list(drafts or [])
        self.chat_responses = list(chat_responses or [])
        self.extract_calls: list[dict] = []
        self.chat_calls: list[dict] = []

    async def extract_transaction(self, messages, image_bytes=None, *, model=None):
        self.extract_calls.append(
            {"messages": messages, "image_bytes": image_bytes, "model": model}
        )
        if not self.drafts:
            raise AssertionError("MockLLM has no draft left")
        draft = self.drafts.pop(0)
        if isinstance(draft, Exception):
            raise draft
        return draft, LLMUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    async def chat(self, messages, tools=None, *, model=None):
        self.chat_calls.append({"messages": messages, "tools": tools, "model": model})
        if not self.chat_responses:
            raise AssertionError("MockLLM has no chat response left")
        response = self.chat_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def event(text: str, *, sender: str = "husband", msg_id: str | None = None, image: bytes | None = None):
    from beankeeper.models import InboundEvent

    return InboundEvent(
        platform="cli_mock",
        client_id="local",
        platform_msg_id=msg_id or f"msg_{uuid.uuid4().hex}",
        chat_id="cli",
        sender_id=sender,
        text=text,
        image_bytes=image,
        received_at=datetime.now(UTC),
    )


def make_runtime(project, llm):
    settings, members, _ = project
    return build_harness(settings, members, llm=llm)


def trace_records(project) -> list[dict]:
    settings, _, _ = project
    records = []
    for path in sorted(settings.app.trace_dir.glob("*.jsonl")):
        records.extend(
            [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        )
    return records


@pytest.mark.asyncio
async def test_fast_commands_are_zero_llm_and_traced(project):
    llm = MockLLM(drafts=[make_draft()])
    harness = make_runtime(project, llm)
    first = await harness.handle(event("瑞幸咖啡 18.5 微信"))
    assert "已记账" in first.text
    llm.extract_calls.clear()
    llm.chat_calls.clear()

    month = await harness.handle(event("/month"))
    assert "家庭支出" in month.text
    assert "18.50" in month.text
    balance = await harness.handle(event("/balance"))
    assert "账户余额" in balance.text
    undo = await harness.handle(event("/undo"))
    assert "已撤销" in undo.text
    assert llm.extract_calls == []
    assert llm.chat_calls == []
    records = trace_records(project)
    command_records = [row for row in records if row["route"].startswith("command:")]
    assert len(command_records) >= 3
    assert all(row["llm_called"] is False for row in command_records)
    harness.close()


@pytest.mark.asyncio
async def test_standard_draft_records_and_trace_is_parseable(project):
    llm = MockLLM(drafts=[make_draft()])
    harness = make_runtime(project, llm)
    result = await harness.handle(event("瑞幸咖啡 18.5 微信"))
    assert "已记账" in result.text
    assert result.platform == "cli_mock"
    assert result.client_id == "local"
    settings, _, _ = project
    text = settings.ledger.month_path(2026, 12).read_text(encoding="utf-8")
    assert "瑞幸咖啡" in text
    records = trace_records(project)
    assert records[-1]["status"] == "recorded"
    assert records[-1]["llm_called"] is True
    assert records[-1]["llm_tokens"] == 15
    assert "image_size" in records[-1]
    assert "data:image" not in json.dumps(records[-1], ensure_ascii=False)
    harness.close()


@pytest.mark.asyncio
async def test_invalid_account_triggers_one_repair_retry(project):
    bad = make_draft(account="Expenses:Food:DoesNotExist")
    good = make_draft(account="Expenses:Food:Coffee")
    llm = MockLLM(drafts=[bad, good])
    harness = make_runtime(project, llm)
    result = await harness.handle(event("咖啡 18.5 微信"))
    assert "已记账" in result.text
    assert len(llm.extract_calls) == 2
    assert "unknown_account" in llm.extract_calls[1]["messages"][-1]["content"]
    records = trace_records(project)
    assert records[-1]["validation_attempts"] == 2
    assert records[-1]["status"] == "recorded"
    harness.close()


@pytest.mark.asyncio
async def test_need_clarification_then_merge_and_record(project):
    clarification = TransactionDraft(
        status="need_clarification",
        missing_fields=["payment_account"],
        clarification_question="用微信还是支付宝？",
    )
    ready = make_draft(amount="35.00", account="Expenses:Food:Groceries", payment="Assets:Husband:WeChat")
    llm = MockLLM(drafts=[clarification, ready])
    harness = make_runtime(project, llm)
    first = await harness.handle(event("花了 35 买菜"))
    assert "还需要一点信息" in first.text
    assert harness.store.pending_count() == 1
    second = await harness.handle(event("微信"))
    assert "已记账" in second.text
    assert len(llm.extract_calls) == 2
    assert "待补全草稿" in llm.extract_calls[1]["messages"][1]["content"]
    assert harness.store.pending_count() == 0
    harness.close()


@pytest.mark.asyncio
async def test_query_loop_last_turn_has_no_tools(project):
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
            usage=LLMUsage(total_tokens=100),
        ),
        LLMReply(
            content="",
            tool_calls=[
                ToolCall(
                    id="call_2",
                    name="search_recent_transactions",
                    arguments={"keyword": "外卖", "limit": 3},
                )
            ],
            usage=LLMUsage(total_tokens=100),
        ),
        LLMReply(content="阶段性结论：本月外卖支出为 0。", usage=LLMUsage(total_tokens=100)),
    ]
    llm = MockLLM(chat_responses=responses)
    harness = make_runtime(project, llm)
    result = await harness.handle(event("上个月我们在外卖上花了多少，比前个月多吗？"))
    assert "阶段性结论" in result.text
    assert len(llm.chat_calls) == 3
    assert llm.chat_calls[0]["tools"] is not None
    assert llm.chat_calls[1]["tools"] is not None
    assert llm.chat_calls[2]["tools"] is None
    records = trace_records(project)
    assert records[-1]["tool_calls"] == 2
    assert records[-1]["route"] == "query"
    harness.close()


@pytest.mark.asyncio
async def test_duplicate_platform_message_is_ignored_without_second_reply(project):
    llm = MockLLM(drafts=[make_draft()])
    harness = make_runtime(project, llm)
    msg_id = "same-message"
    first = await harness.handle(event("咖啡 18.5", msg_id=msg_id))
    second = await harness.handle(event("咖啡 18.5", msg_id=msg_id))
    assert first is not None
    assert second is None
    assert len(llm.extract_calls) == 1
    records = trace_records(project)
    assert records[-1]["status"] == "duplicate"
    harness.close()


@pytest.mark.asyncio
async def test_image_bytes_reach_multimodal_extractor(project):
    llm = MockLLM(drafts=[make_draft(payee="小票商户")])
    harness = make_runtime(project, llm)
    result = await harness.handle(event("小票", image=b"\xff\xd8fakejpeg"))
    assert "已记账" in result.text
    assert llm.extract_calls[0]["image_bytes"] == b"\xff\xd8fakejpeg"
    records = trace_records(project)
    assert records[-1]["image_present"] is True
    assert records[-1]["image_size"] == 10
    harness.close()


@pytest.mark.asyncio
async def test_force_command_records_duplicate_without_llm(project):
    llm = MockLLM(drafts=[make_draft(), make_draft()])
    harness = make_runtime(project, llm)
    first = await harness.handle(event("咖啡 18.5"))
    assert "已记账" in first.text
    duplicate = await harness.handle(event("咖啡 18.5"))
    assert "疑似重复" in duplicate.text
    llm.extract_calls.clear()
    forced = await harness.handle(event("/force"))
    assert "已记账" in forced.text
    assert llm.extract_calls == []
    assert harness.store.pending_count() == 0
    harness.close()
