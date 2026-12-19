"""Typed contracts shared by the ledger, harness, and adapters.

Money is always ``Decimal``. The only place a float may appear is an adapter's
raw HTTP payload; it must be converted before it reaches this module.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class InboundEvent(BaseModel):
    platform: str
    client_id: str
    platform_msg_id: str
    chat_id: str
    sender_id: str
    text: str = ""
    image_bytes: bytes | None = None
    reply_context: dict[str, Any] = Field(default_factory=dict)
    received_at: datetime


class OutboundMessage(BaseModel):
    platform: str
    client_id: str
    chat_id: str
    text: str
    reply_context: dict[str, Any] = Field(default_factory=dict)


class PostingDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: str
    amount: Decimal
    currency: str = "CNY"

    @field_validator("amount", mode="before")
    @classmethod
    def _no_float(cls, value: Any) -> Any:
        if isinstance(value, float):
            # Pydantic would accept it, but a float has already lost precision.
            return Decimal(str(value))
        return value


class TransactionDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ready", "need_clarification", "not_a_transaction"]
    tx_date: date | None = None
    payee: str = ""
    narration: str = ""
    tags: list[str] = Field(default_factory=list)
    postings: list[PostingDraft] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    clarification_question: str | None = None
    evidence: str = ""

    @field_validator("tx_date", mode="before")
    @classmethod
    def _blank_date(cls, value: Any) -> Any:
        if value == "":
            return None
        return value


class ValidationIssue(BaseModel):
    code: str
    message: str
    account: str | None = None
    posting_index: int | None = None


class RecordResult(BaseModel):
    status: Literal["recorded", "duplicate", "invalid", "error"]
    tx_id: str | None = None
    message: str = ""
    issues: list[ValidationIssue] = Field(default_factory=list)
    fingerprint: str | None = None
    file_path: str | None = None


class UndoResult(BaseModel):
    status: Literal["undone", "not_found", "forbidden", "error"]
    tx_id: str | None = None
    message: str = ""
    file_path: str | None = None


class ToolCallRecord(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    ok: bool = True
    error: str | None = None
    rows: int = 0


class LLMUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class TraceRecord(BaseModel):
    """One append-only JSONL observation for one inbound message."""

    model_config = ConfigDict(extra="allow")

    trace_id: str
    timestamp: datetime
    platform: str
    client_id: str
    platform_msg_id: str
    chat_id: str
    sender_id: str
    member_id: str | None = None
    route: str
    status: str
    text_preview: str = ""
    text_length: int = 0
    image_present: bool = False
    image_size: int = 0
    llm_called: bool = False
    llm_model: str | None = None
    llm_turns: int = 0
    llm_tokens: int = 0
    tool_calls: int = 0
    validation_attempts: int = 0
    latency_ms: int = 0
    tx_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
