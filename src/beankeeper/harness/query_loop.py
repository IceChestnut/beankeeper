"""Bounded read-only query loop with a tool-free final turn."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

from beankeeper.config import BudgetConfig, MemberConfig
from beankeeper.ledger.queries import LedgerQueries, QueryError
from beankeeper.models import LLMUsage

from .context import ContextBuilder
from .llm_client import LLMBackend, LLMError, ToolCall


@dataclass
class QueryResult:
    answer: str
    status: str = "ok"
    llm_called: bool = True
    turns: int = 0
    tool_calls: int = 0
    usage: LLMUsage = field(default_factory=LLMUsage)
    uncovered: str = ""
    error_code: str | None = None


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_recent_transactions",
            "description": "Search the family's recent ledger transactions by keyword. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "商户、说明或科目关键词"},
                    "member_id": {"type": "string", "description": "可选，家庭成员 ID"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["keyword"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_monthly_expense_summary",
            "description": "Get one month's expense total and category breakdown. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {
                    "year": {"type": "integer"},
                    "month": {"type": "integer", "minimum": 1, "maximum": 12},
                    "member_id": {"type": "string"},
                },
                "required": ["year", "month"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_account_balances",
            "description": "Get balances for accounts with a prefix such as Assets: or Assets:Husband:. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"account_prefix": {"type": "string"}},
                "required": ["account_prefix"],
                "additionalProperties": False,
            },
        },
    },
]

_ALLOWED_ARGS = {
    "search_recent_transactions": {"keyword", "member_id", "limit"},
    "get_monthly_expense_summary": {"year", "month", "member_id"},
    "get_account_balances": {"account_prefix"},
}


class QueryLoop:
    def __init__(
        self,
        *,
        queries: LedgerQueries,
        llm: LLMBackend,
        context: ContextBuilder,
        budgets: BudgetConfig,
    ):
        self.queries = queries
        self.llm = llm
        self.context = context
        self.budgets = budgets

    async def run(self, text: str, member_id: str, member: MemberConfig) -> QueryResult:
        messages: list[dict[str, Any]] = self.context.query_messages(text, member_id, member)
        usage = LLMUsage()
        tool_calls = 0
        turns = 0
        last_content = ""
        uncovered = ""
        started = time.monotonic()

        for turn in range(self.budgets.query_max_turns):
            elapsed = time.monotonic() - started
            final_turn = (
                turn == self.budgets.query_max_turns - 1
                or tool_calls >= self.budgets.query_max_tool_calls
                or usage.total_tokens >= self.budgets.query_max_tokens
                or elapsed >= self.budgets.query_deadline
            )
            if final_turn and (tool_calls > 0 or usage.total_tokens > 0):
                uncovered = "受轮次/工具/Token 预算限制，未覆盖的查询范围需在后续追问中补充。"
            remaining = max(0.1, self.budgets.query_deadline - elapsed)
            try:
                reply = await asyncio.wait_for(
                    self.llm.chat(
                        messages,
                        tools=None if final_turn else TOOL_SPECS,
                    ),
                    timeout=remaining,
                )
            except TimeoutError:
                return QueryResult(
                    answer=(
                        last_content.strip()
                        or "查询总时限已到，但尚未收集到足够证据形成结论。"
                    )
                    + "\n\n（查询总时限已到，未覆盖的查询范围请后续补充。）",
                    status="budget_exhausted",
                    turns=turns,
                    tool_calls=tool_calls,
                    usage=usage,
                    uncovered="查询总时限已到。",
                    error_code="deadline_exceeded",
                )
            except LLMError as exc:
                return QueryResult(
                    answer=f"查账失败：{exc}",
                    status="error",
                    turns=turns,
                    tool_calls=tool_calls,
                    usage=usage,
                    error_code="llm_error",
                )
            turns += 1
            usage = _add_usage(usage, reply.usage)
            if reply.content:
                last_content = reply.content

            if final_turn or not reply.tool_calls:
                answer = reply.content.strip() or last_content.strip()
                if not answer:
                    answer = "没有足够信息形成结论。"
                if uncovered:
                    answer = f"{answer}\n\n（{uncovered}）"
                return QueryResult(
                    answer=answer,
                    turns=turns,
                    tool_calls=tool_calls,
                    usage=usage,
                    uncovered=uncovered,
                )

            messages.append(reply.assistant_message)
            for call in reply.tool_calls:
                if tool_calls >= self.budgets.query_max_tool_calls:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": json.dumps(
                                {"error": "tool call budget exhausted"}, ensure_ascii=False
                            ),
                        }
                    )
                    uncovered = "工具调用预算已用尽。"
                    continue
                tool_calls += 1
                result = await self._execute_tool(call)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": result,
                    }
                )
            if tool_calls >= self.budgets.query_max_tool_calls:
                uncovered = "工具调用预算已用尽。"
            if time.monotonic() - started >= self.budgets.query_deadline:
                uncovered = "查询总时限已到。"
                # Do not execute more tools; the next iteration is forced into
                # the tool-free final-answer path.
                continue

        return QueryResult(
            answer=last_content.strip() or "查询预算已用尽，未能形成结论。",
            status="budget_exhausted",
            turns=turns,
            tool_calls=tool_calls,
            usage=usage,
            uncovered=uncovered or "轮次预算已用尽。",
            error_code="budget_exhausted",
        )

    async def _execute_tool(self, call: ToolCall) -> str:
        allowed = _ALLOWED_ARGS.get(call.name)
        if allowed is None:
            return json.dumps({"error": f"unknown tool {call.name}"}, ensure_ascii=False)
        args = {key: value for key, value in call.arguments.items() if key in allowed}
        try:
            if call.name == "search_recent_transactions":
                value = await asyncio.wait_for(
                    asyncio.to_thread(
                        self.queries.search_recent_transactions,
                        str(args.get("keyword", "")),
                        args.get("member_id"),
                        int(args.get("limit", 5)),
                    ),
                    timeout=self.budgets.query_tool_timeout,
                )
            elif call.name == "get_monthly_expense_summary":
                value = await asyncio.wait_for(
                    asyncio.to_thread(
                        self.queries.get_monthly_expense_summary,
                        int(args["year"]),
                        int(args["month"]),
                        args.get("member_id"),
                    ),
                    timeout=self.budgets.query_tool_timeout,
                )
            else:
                value = await asyncio.wait_for(
                    asyncio.to_thread(
                        self.queries.get_account_balances,
                        str(args.get("account_prefix", "Assets:")),
                    ),
                    timeout=self.budgets.query_tool_timeout,
                )
            return json.dumps(value, ensure_ascii=False, default=str)
        except TimeoutError:
            return json.dumps({"error": "tool timed out"}, ensure_ascii=False)
        except (KeyError, TypeError, ValueError, QueryError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)


def _add_usage(left: LLMUsage, right: LLMUsage) -> LLMUsage:
    return LLMUsage(
        prompt_tokens=left.prompt_tokens + right.prompt_tokens,
        completion_tokens=left.completion_tokens + right.completion_tokens,
        total_tokens=left.total_tokens + right.total_tokens,
    )
