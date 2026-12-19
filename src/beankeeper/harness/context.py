"""Deterministic prompt context assembly.

The model receives a compact, pre-computed view of the family ledger. It never
gets a file path or a query language.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from beankeeper.config import MemberConfig, MembersConfig
from beankeeper.ledger.queries import LedgerQueries
from beankeeper.models import InboundEvent, TransactionDraft


class ContextBuilder:
    def __init__(
        self,
        members: MembersConfig,
        queries: LedgerQueries,
        *,
        prompts_dir: str | Path | None = None,
    ):
        self.members = members
        self.queries = queries
        self.prompts_dir = Path(prompts_dir) if prompts_dir else self._find_prompts_dir()
        self._cache: dict[str, str] = {}

    @staticmethod
    def _find_prompts_dir() -> Path:
        candidates = [
            Path(__file__).resolve().parents[1] / "prompts",
            Path(__file__).resolve().parents[3] / "prompts",
            Path.cwd() / "prompts",
        ]
        for candidate in candidates:
            if candidate.is_dir():
                return candidate
        return candidates[0]

    def prompt(self, name: str) -> str:
        if name not in self._cache:
            path = self.prompts_dir / name
            self._cache[name] = path.read_text(encoding="utf-8") if path.exists() else ""
        return self._cache[name]

    def _account_view(self, member: MemberConfig) -> list[str]:
        member_accounts = {member.default_asset_account, *member.aliases.values()}
        prefixes = {account.rsplit(":", 1)[0] + ":" for account in member_accounts}
        result = []
        for account in self.queries.open_accounts():
            if account.startswith(("Expenses:", "Income:")) or any(account.startswith(prefix) for prefix in prefixes):
                result.append(account)
        return result

    def _similar_history(self, text: str, member_id: str, limit: int = 5) -> list[dict]:
        tokens = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", text or "")
        rows: list[dict] = []
        seen: set[str] = set()
        for token in tokens[:4]:
            for row in self.queries.search_recent_transactions(token, member_id=member_id, limit=limit):
                key = row.get("tx_id") or f"{row.get('date')}:{row.get('payee')}"
                if key not in seen:
                    seen.add(key)
                    rows.append(row)
                if len(rows) >= limit:
                    return rows
        if len(rows) < limit:
            for row in self.queries.search_recent_transactions("", member_id=member_id, limit=limit):
                key = row.get("tx_id") or f"{row.get('date')}:{row.get('payee')}"
                if key not in seen:
                    seen.add(key)
                    rows.append(row)
                if len(rows) >= limit:
                    break
        return rows

    def record_messages(
        self,
        event: InboundEvent,
        member_id: str,
        member: MemberConfig,
        *,
        pending: dict | None = None,
        today: date | None = None,
    ) -> list[dict[str, str]]:
        today = today or date.today()
        weekday = "一二三四五六日"[today.weekday()]
        accounts = self._account_view(member)
        aliases = "\n".join(f"- {alias} -> {account}" for alias, account in member.aliases.items())
        history = json.dumps(self._similar_history(event.text, member_id), ensure_ascii=False)
        pending_text = ""
        if pending is not None:
            pending_draft: TransactionDraft = pending["draft"]
            pending_text = (
                "\n待补全草稿（请合并用户的新消息，不要丢弃已确认字段）：\n"
                + pending_draft.model_dump_json(indent=2)
                + f"\n原始消息：{pending.get('original_text', '')}\n"
            )
        image_note = (
            "用户同时发送了一张小票图片，请结合图片中的日期、商户、金额和明细。"
            if event.image_bytes
            else "本条消息没有图片。"
        )
        user = f"""当前日期：{today.isoformat()}（星期{weekday}）
发送者：{member_id}（{member.display_name}）
默认资金账户：{member.default_asset_account}
账户别名：
{aliases or "- （无）"}

可用科目（只能使用这些）：
{chr(10).join(f"- {account}" for account in accounts)}

最近相似历史分录（只作为分类风格参考，不要复制其中金额）：
{history}
{pending_text}
{image_note}

用户消息：
{event.text or "（仅图片）"}
"""
        return [
            {"role": "system", "content": self.prompt("record_system.md")},
            {"role": "user", "content": user},
        ]

    def query_messages(
        self,
        text: str,
        member_id: str,
        member: MemberConfig,
        *,
        today: date | None = None,
    ) -> list[dict[str, str]]:
        today = today or date.today()
        user = f"""当前日期：{today.isoformat()}
发送者：{member_id}（{member.display_name}）
默认资金账户：{member.default_asset_account}
家庭成员：{", ".join(self.members.members)}

用户问题：
{text}
"""
        return [
            {"role": "system", "content": self.prompt("query_system.md")},
            {"role": "user", "content": user},
        ]
