"""Harness orchestration: deterministic commands first, bounded LLM flows second."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from beankeeper.config import MembersConfig, Settings
from beankeeper.ledger.queries import LedgerQueries
from beankeeper.ledger.service import LedgerService
from beankeeper.models import InboundEvent, OutboundMessage
from beankeeper.state.store import StateStore

from .context import ContextBuilder
from .llm_client import LLMBackend, OpenAICompatClient
from .query_loop import QueryLoop
from .record_flow import FlowResult, RecordFlow
from .router import Router
from .trace import TraceRecorder


class Harness:
    def __init__(
        self,
        *,
        settings: Settings,
        members: MembersConfig,
        store: StateStore,
        ledger: LedgerService,
        queries: LedgerQueries,
        llm: LLMBackend,
        trace: TraceRecorder | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.settings = settings
        self.members = members
        self.store = store
        self.ledger = ledger
        self.queries = queries
        self.llm = llm
        self.router = Router()
        self.context = ContextBuilder(members, queries)
        self.record_flow = RecordFlow(
            ledger=ledger,
            store=store,
            llm=llm,
            context=self.context,
            budgets=settings.budgets,
            pending=settings.pending,
        )
        self.query_loop = QueryLoop(
            queries=queries,
            llm=llm,
            context=self.context,
            budgets=settings.budgets,
        )
        self.trace = trace or TraceRecorder(settings.app.trace_dir)
        self.clock = clock or (lambda: datetime.now(ZoneInfo(settings.app.timezone)))

    async def handle(self, event: InboundEvent) -> OutboundMessage | None:
        resolved = self.members.resolve(event.platform, event.client_id, event.sender_id)
        member_id = resolved[0] if resolved else None
        member = resolved[1] if resolved else None
        route_kind = "unbound" if resolved is None else self.router.route(event.text).kind
        trace = self.trace.start(event, member_id=member_id, route=route_kind)
        started = time.perf_counter()
        try:
            if not self.store.claim_message(
                event.platform, event.client_id, event.platform_msg_id
            ):
                trace.route = "idempotent"
                trace.status = "duplicate"
                return None

            if resolved is None or member is None:
                trace.route = "unbound"
                trace.status = "unbound"
                trace.error_code = "identity_not_configured"
                self.store.set_message_status(
                    event.platform,
                    event.client_id,
                    event.platform_msg_id,
                    "unbound",
                )
                return self._outbound(
                    event,
                    "当前账号未绑定家庭成员。请管理员在 config/members.yaml 中配置 "
                    "(platform, client_id, sender_id) 映射。",
                )

            decision = self.router.route(event.text)
            trace.route = decision.kind if decision.command is None else f"command:{decision.command}"
            if decision.kind == "command":
                flow = await self._handle_command(decision.command or "help", decision.args or [], member_id, member)
            elif decision.kind == "query":
                query_result = await self.query_loop.run(event.text, member_id, member)
                trace.llm_called = query_result.llm_called
                trace.llm_turns = query_result.turns
                trace.llm_tokens = query_result.usage.total_tokens
                trace.tool_calls = query_result.tool_calls
                trace.status = query_result.status
                trace.error_code = query_result.error_code
                trace.meta["uncovered"] = query_result.uncovered
                flow = FlowResult(
                    reply=query_result.answer,
                    status=query_result.status,
                    llm_called=query_result.llm_called,
                    llm_turns=query_result.turns,
                    usage=query_result.usage,
                    error_code=query_result.error_code,
                )
            else:
                flow = await self.record_flow.handle(event, member_id, member)
                trace.llm_called = flow.llm_called
                trace.llm_turns = flow.llm_turns
                trace.llm_tokens = flow.usage.total_tokens
                trace.validation_attempts = flow.validation_attempts
                trace.tx_id = flow.tx_id
                trace.status = flow.status
                trace.error_code = flow.error_code
                trace.meta.update(flow.meta)

            trace.status = flow.status
            trace.error_code = flow.error_code or trace.error_code
            self.store.set_message_status(
                event.platform,
                event.client_id,
                event.platform_msg_id,
                "done" if flow.status in {"recorded", "ok", "not_a_transaction", "need_clarification"} else flow.status,
            )
            return self._outbound(event, flow.reply)
        except Exception as exc:  # noqa: BLE001 - one bad message must not kill the adapter
            trace.status = "error"
            trace.error_code = "unhandled_error"
            trace.error_message = str(exc)[:500]
            self.store.set_message_status(
                event.platform, event.client_id, event.platform_msg_id, "error"
            )
            return self._outbound(event, f"处理消息时发生内部错误：{exc}")
        finally:
            trace.latency_ms = int((time.perf_counter() - started) * 1000)
            self.trace.write(trace)

    async def _handle_command(
        self,
        command: str,
        args: list[str],
        member_id: str,
        member,
    ) -> FlowResult:
        if command == "month":
            return self._month_command(args)
        if command == "balance":
            return self._balance_command(member_id, member)
        if command == "undo":
            result = await self.ledger.undo_last(member_id)
            return FlowResult(reply=result.message, status=result.status, tx_id=result.tx_id)
        if command == "cancel":
            self.store.clear_pending(member_id)
            return FlowResult(reply="已取消当前待补全的记账草稿。", status="ok")
        if command == "force":
            return await self.record_flow.force_pending(member_id, member)
        return FlowResult(reply=self._help_text(), status="ok")

    def _month_command(self, args: list[str]) -> FlowResult:
        now = self.clock()
        if args:
            try:
                year_text, month_text = args[0].split("-", 1)
                year, month = int(year_text), int(month_text)
                if not 1 <= month <= 12:
                    raise ValueError
            except (ValueError, TypeError):
                return FlowResult(
                    reply="用法：/month 或 /month YYYY-MM，例如 /month 2026-12",
                    status="bad_command",
                )
        else:
            year, month = now.year, now.month
        summary = self.queries.get_monthly_expense_summary(year, month)
        lines = [
            f"📅 {summary['period']} 家庭支出",
            f"合计：{summary['total_expense']} {summary['currency']}（{summary['transaction_count']} 笔）",
        ]
        for row in summary["by_account"]:
            lines.append(f"- {row['account']}: {row['amount']}")
        if summary["truncated"]:
            lines.append("（仅显示前 20 个科目）")
        return FlowResult(reply="\n".join(lines), status="ok")

    def _balance_command(self, member_id: str, member) -> FlowResult:
        prefix = member.default_asset_account.rsplit(":", 1)[0] + ":"
        rows = self.queries.get_account_balances(prefix)
        if not rows:
            return FlowResult(reply=f"{prefix} 下暂无余额记录。", status="ok")
        lines = [f"💰 {member.display_name} 的账户余额"]
        for row in rows:
            lines.append(f"- {row['account']}: {row['balance']} {row['currency']}")
        return FlowResult(reply="\n".join(lines), status="ok")

    @staticmethod
    def _help_text() -> str:
        return (
            "可用指令：\n"
            "/month [YYYY-MM]  月度支出汇总\n"
            "/balance          常用资金账户余额\n"
            "/undo             撤销我 24 小时内最后一笔记录\n"
            "/cancel           取消待补全草稿\n"
            "/force            确认记录疑似重复的交易\n"
            "也可以直接说“微信花了 20 买水果”或问“上个月外卖花了多少”。"
        )

    @staticmethod
    def _outbound(event: InboundEvent, text: str) -> OutboundMessage:
        return OutboundMessage(
            platform=event.platform,
            client_id=event.client_id,
            chat_id=event.chat_id,
            text=text[:4000],
            reply_context=dict(event.reply_context),
        )

    def close(self) -> None:
        self.store.close()


def build_harness(
    settings: Settings,
    members: MembersConfig,
    *,
    llm: LLMBackend | None = None,
    store: StateStore | None = None,
    trace: TraceRecorder | None = None,
) -> Harness:
    store = store or StateStore(settings.app.sqlite_path)
    ledger = LedgerService(
        settings.ledger,
        members,
        store=store,
        dedup_window_minutes=settings.dedup.window_minutes,
    )
    queries = LedgerQueries(settings.ledger, max_rows=settings.budgets.max_rows)
    return Harness(
        settings=settings,
        members=members,
        store=store,
        ledger=ledger,
        queries=queries,
        llm=llm or OpenAICompatClient(settings.llm),
        trace=trace,
    )

