"""Deterministic fast commands and the record/query route heuristic."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class RouteDecision:
    kind: Literal["command", "query", "record"]
    command: str | None = None
    args: list[str] | None = None


_COMMANDS = {
    "/undo": "undo",
    "/month": "month",
    "/balance": "balance",
    "/cancel": "cancel",
    "/force": "force",
    "/help": "help",
    "/start": "help",
}

_QUERY_RE = re.compile(
    r"(多少|几笔|几项|统计|汇总|查询|查一下|查查|账单|花销|支出|余额|对比|相比|"
    r"比上个月|比上月|比前个|最近.*(花|用|支出)|今年|去年|上月|这个月|本月)"
)


class Router:
    def route(self, text: str) -> RouteDecision:
        stripped = (text or "").strip()
        if not stripped:
            return RouteDecision("record")
        first = stripped.split(maxsplit=1)[0].lower()
        if first.startswith("/"):
            command = _COMMANDS.get(first)
            if command is None:
                return RouteDecision("command", "help", [])
            parts = stripped.split()
            return RouteDecision("command", command, parts[1:])
        if stripped.endswith(("?", "？")) or _QUERY_RE.search(stripped):
            return RouteDecision("query")
        return RouteDecision("record")

