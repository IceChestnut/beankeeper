"""Canonical Beancount formatting and content fingerprints."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from beankeeper.models import PostingDraft, TransactionDraft

_CENT = Decimal("0.01")
_TAG_RE = re.compile(r"[^0-9A-Za-z_\-:]")


def quantize_money(value: Decimal) -> Decimal:
    """Round to cents using financial half-up, never through float."""
    if not value.is_finite():
        raise ValueError("amount must be finite")
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def format_money(value: Decimal) -> str:
    return f"{quantize_money(value):.2f}"


def normalize_tag(tag: str) -> str:
    cleaned = _TAG_RE.sub("_", tag.strip().lstrip("#"))
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned[:40]


def escape_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")


def new_tx_id(tx_date: date | None = None) -> str:
    day = (tx_date or date.today()).strftime("%Y%m%d")
    return f"tx_{day}_{uuid.uuid4().hex[:8]}"


def canonical_fingerprint(draft: TransactionDraft, member_id: str) -> str:
    """Hash the business identity of a draft.

    The fingerprint deliberately excludes narration/tags/evidence: two messages
    for the same amount, payee, member, and date within the dedup window are
    treated as the same business event.
    """
    postings = sorted(
        (
            {
                "account": posting.account.strip(),
                "amount": format_money(posting.amount),
                "currency": posting.currency.upper(),
            }
            for posting in draft.postings
        ),
        key=lambda item: (item["account"], item["amount"], item["currency"]),
    )
    payload = {
        "tx_date": draft.tx_date.isoformat() if draft.tx_date else None,
        "postings": postings,
        "member_id": member_id,
        "payee": " ".join(draft.payee.casefold().split()),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def format_transaction(
    draft: TransactionDraft,
    *,
    member_id: str,
    source: str,
    tx_id: str,
    recorded_at: datetime,
    extra_tags: list[str] | None = None,
) -> str:
    if draft.tx_date is None:
        raise ValueError("a ready draft must have tx_date")
    if not draft.postings:
        raise ValueError("a transaction needs at least one posting")

    tags: list[str] = []
    for tag in [*draft.tags, *(extra_tags or []), "family"]:
        normalized = normalize_tag(tag)
        if normalized and normalized not in tags:
            tags.append(normalized)
    tag_text = "".join(f" #{tag}" for tag in tags)

    payee = escape_string(draft.payee.strip())
    narration = escape_string(draft.narration.strip() or draft.payee.strip() or "transaction")
    lines = [
        f'{draft.tx_date.isoformat()} * "{payee}" "{narration}"{tag_text}',
        f'  tx_id: "{escape_string(tx_id)}"',
        f'  member: "{escape_string(member_id)}"',
        f'  source: "{escape_string(source)}"',
        f'  recorded_at: "{recorded_at.isoformat()}"',
    ]
    for posting in draft.postings:
        lines.append(
            f"  {posting.account:<32} {format_money(posting.amount):>12} {posting.currency.upper()}"
        )
    return "\n".join(lines) + "\n"


def posting_key(posting: PostingDraft) -> tuple[str, str, str]:
    return (
        posting.account.strip(),
        format_money(posting.amount),
        posting.currency.upper(),
    )

