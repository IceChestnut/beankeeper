"""One structured-output extraction, at most one deterministic repair retry."""

from __future__ import annotations

from dataclasses import dataclass, field

from beankeeper.config import BudgetConfig, MemberConfig, PendingConfig
from beankeeper.ledger.service import LedgerService
from beankeeper.ledger.validator import LedgerValidator
from beankeeper.models import InboundEvent, LLMUsage, RecordResult, TransactionDraft
from beankeeper.state.store import StateStore

from .context import ContextBuilder
from .llm_client import LLMBackend, LLMError


@dataclass
class FlowResult:
    reply: str
    status: str
    tx_id: str | None = None
    llm_called: bool = False
    llm_turns: int = 0
    usage: LLMUsage = field(default_factory=LLMUsage)
    validation_attempts: int = 0
    error_code: str | None = None
    meta: dict = field(default_factory=dict)


class RecordFlow:
    def __init__(
        self,
        *,
        ledger: LedgerService,
        store: StateStore,
        llm: LLMBackend,
        context: ContextBuilder,
        budgets: BudgetConfig,
        pending: PendingConfig,
    ):
        self.ledger = ledger
        self.store = store
        self.llm = llm
        self.context = context
        self.budgets = budgets
        self.pending = pending

    async def handle(
        self,
        event: InboundEvent,
        member_id: str,
        member: MemberConfig,
    ) -> FlowResult:
        pending = self.store.get_pending(member_id)
        if pending is not None and pending.get("kind") not in {"clarification", "repair"}:
            pending = None
        messages = self.context.record_messages(
            event, member_id, member, pending=pending
        )
        usage = LLMUsage()
        turns = 0
        try:
            draft, response_usage = await self.llm.extract_transaction(
                messages, event.image_bytes
            )
            turns += 1
            usage = _add_usage(usage, response_usage)
        except LLMError as exc:
            return FlowResult(
                reply=f"模型解析失败：{exc}",
                status="error",
                llm_called=True,
                llm_turns=turns,
                usage=usage,
                error_code="llm_error",
            )

        if draft.status == "not_a_transaction":
            self.store.clear_pending(member_id)
            return FlowResult(
                reply="这条消息看起来不是一笔收支。若要记账，请告诉我金额、商户和付款方式。",
                status="not_a_transaction",
                llm_called=True,
                llm_turns=turns,
                usage=usage,
            )

        if draft.status == "need_clarification":
            original = event.text
            if pending is not None:
                original = f"{pending.get('original_text', '')} {event.text}".strip()
            self.store.save_pending(
                member_id,
                draft,
                original,
                ttl_minutes=self.pending.ttl_minutes,
                kind="clarification",
            )
            question = draft.clarification_question or "请补充付款账户或金额。"
            return FlowResult(
                reply=f"还需要一点信息：{question}",
                status="need_clarification",
                llm_called=True,
                llm_turns=turns,
                usage=usage,
            )

        result = await self.ledger.record_transaction(
            draft,
            member_id=member_id,
            source=f"{event.platform}:{event.client_id}",
        )
        attempts = 1

        if result.status == "invalid" and attempts <= self.budgets.record_max_repair_attempts:
            repair_messages = [
                *messages,
                {"role": "assistant", "content": draft.model_dump_json()},
                {
                    "role": "user",
                    "content": (
                        "确定性校验失败，请只修正下列问题并重新输出完整 JSON 草稿。"
                        "不要改变已经正确的金额和日期。\n"
                        + LedgerValidator.format_issues(result.issues)
                    ),
                },
            ]
            try:
                repaired, response_usage = await self.llm.extract_transaction(
                    repair_messages, event.image_bytes
                )
                turns += 1
                attempts += 1
                usage = _add_usage(usage, response_usage)
            except LLMError as exc:
                return FlowResult(
                    reply=f"模型修复失败：{exc}",
                    status="error",
                    llm_called=True,
                    llm_turns=turns,
                    usage=usage,
                    validation_attempts=attempts,
                    error_code="llm_error",
                )
            if repaired.status == "ready":
                draft = repaired
                result = await self.ledger.record_transaction(
                    repaired,
                    member_id=member_id,
                    source=f"{event.platform}:{event.client_id}",
                )
            elif repaired.status == "need_clarification":
                self.store.save_pending(
                    member_id,
                    repaired,
                    event.text,
                    ttl_minutes=self.pending.ttl_minutes,
                    kind="clarification",
                )
                question = repaired.clarification_question or "请补充付款账户或金额。"
                return FlowResult(
                    reply=f"还需要一点信息：{question}",
                    status="need_clarification",
                    llm_called=True,
                    llm_turns=turns,
                    usage=usage,
                    validation_attempts=attempts,
                )
            elif repaired.status == "not_a_transaction":
                self.store.clear_pending(member_id)
                return FlowResult(
                    reply="这条消息看起来不是一笔收支。若要记账，请告诉我金额、商户和付款方式。",
                    status="not_a_transaction",
                    llm_called=True,
                    llm_turns=turns,
                    usage=usage,
                    validation_attempts=attempts,
                )

        if result.status == "duplicate":
            self.store.save_pending(
                member_id,
                draft,
                event.text,
                ttl_minutes=self.pending.ttl_minutes,
                kind="force",
            )
            return FlowResult(
                reply=result.message,
                status="duplicate",
                llm_called=True,
                llm_turns=turns,
                usage=usage,
                validation_attempts=attempts,
                meta={"tx_id": result.tx_id},
            )

        if result.status == "invalid":
            self.store.save_pending(
                member_id,
                draft,
                event.text,
                ttl_minutes=self.pending.ttl_minutes,
                kind="repair",
            )
            return FlowResult(
                reply="记账未通过校验：\n"
                + LedgerValidator.format_issues(result.issues)
                + "\n请补充或修正后再试。",
                status="invalid",
                llm_called=True,
                llm_turns=turns,
                usage=usage,
                validation_attempts=attempts,
                error_code="validation_failed",
            )

        if result.status == "error":
            return FlowResult(
                reply=f"记账失败：{result.message}",
                status="error",
                llm_called=True,
                llm_turns=turns,
                usage=usage,
                validation_attempts=attempts,
                error_code="ledger_error",
            )

        self.store.clear_pending(member_id)
        return FlowResult(
            reply=self._success_reply(draft, result),
            status="recorded",
            tx_id=result.tx_id,
            llm_called=True,
            llm_turns=turns,
            usage=usage,
            validation_attempts=attempts,
            meta={"file_path": result.file_path},
        )

    async def force_pending(self, member_id: str, member: MemberConfig) -> FlowResult:
        pending = self.store.get_pending(member_id)
        if pending is None or pending.get("kind") != "force":
            return FlowResult(
                reply="没有待确认的重复记录。",
                status="not_found",
                llm_called=False,
            )
        draft: TransactionDraft = pending["draft"]
        result = await self.ledger.record_transaction(
            draft,
            member_id=member_id,
            source="force",
            force=True,
        )
        if result.status == "recorded":
            self.store.clear_pending(member_id)
            return FlowResult(
                reply=self._success_reply(draft, result),
                status="recorded",
                tx_id=result.tx_id,
                llm_called=False,
            )
        return FlowResult(
            reply=f"仍然无法记账：{result.message}",
            status=result.status,
            llm_called=False,
            error_code="force_failed",
        )

    @staticmethod
    def _success_reply(draft: TransactionDraft, result: RecordResult) -> str:
        amount = ""
        for posting in draft.postings:
            if posting.amount > 0:
                amount = f"{posting.amount:.2f} {posting.currency}"
                break
        title = " ".join(part for part in (draft.payee, draft.narration) if part)
        return (
            f"✅ 已记账：{draft.tx_date} {title}\n"
            f"金额：{amount}\n"
            f"tx_id：{result.tx_id}"
        )


def _add_usage(left: LLMUsage, right: LLMUsage) -> LLMUsage:
    return LLMUsage(
        prompt_tokens=left.prompt_tokens + right.prompt_tokens,
        completion_tokens=left.completion_tokens + right.completion_tokens,
        total_tokens=left.total_tokens + right.total_tokens,
    )
