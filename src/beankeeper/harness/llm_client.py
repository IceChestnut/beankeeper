"""OpenAI-compatible LLM adapter.

Only this module knows the OpenAI SDK. The rest of the harness depends on the
small ``LLMBackend`` protocol so tests can use a deterministic mock.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from beankeeper.config import LLMConfig
from beankeeper.models import LLMUsage, TransactionDraft


class LLMError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMReply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: LLMUsage = field(default_factory=LLMUsage)
    raw: Any = None

    @property
    def assistant_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in self.tool_calls
            ]
        return message


class LLMBackend(Protocol):
    async def extract_transaction(
        self,
        messages: list[dict[str, Any]],
        image_bytes: bytes | None = None,
        *,
        model: str | None = None,
    ) -> tuple[TransactionDraft, LLMUsage]:
        ...

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
    ) -> LLMReply:
        ...


def _strip_fences(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _image_mime_type(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _usage(raw: Any) -> LLMUsage:
    usage = getattr(raw, "usage", None)
    if usage is None:
        return LLMUsage()
    if isinstance(usage, dict):
        return LLMUsage(
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        )
    return LLMUsage(
        prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
        completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
        total_tokens=int(getattr(usage, "total_tokens", 0) or 0),
    )


class OpenAICompatClient:
    def __init__(self, config: LLMConfig):
        self.config = config
        self._client = None

    def _ensure_client(self):
        if not self.config.api_key:
            raise LLMError(
                "OPENAI_API_KEY is empty; configure llm.api_key through an environment variable"
            )
        if self._client is None:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(
                api_key=self.config.api_key,
                base_url=self.config.base_url,
                timeout=self.config.request_timeout,
                max_retries=self.config.max_retries,
            )
        return self._client

    @staticmethod
    def _image_messages(messages: list[dict[str, Any]], image_bytes: bytes | None) -> list[dict[str, Any]]:
        if not image_bytes:
            return messages
        prepared = [dict(message) for message in messages]
        for index in range(len(prepared) - 1, -1, -1):
            if prepared[index].get("role") != "user":
                continue
            text = prepared[index].get("content", "")
            encoded = base64.b64encode(image_bytes).decode("ascii")
            mime = _image_mime_type(image_bytes)
            prepared[index] = {
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{encoded}"},
                    },
                ],
            }
            break
        return prepared

    def _response_format(self) -> dict[str, Any]:
        if self.config.structured_mode == "json_object":
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "transaction_draft",
                "schema": TransactionDraft.model_json_schema(),
                "strict": False,
            },
        }

    async def extract_transaction(
        self,
        messages: list[dict[str, Any]],
        image_bytes: bytes | None = None,
        *,
        model: str | None = None,
    ) -> tuple[TransactionDraft, LLMUsage]:
        client = self._ensure_client()
        chosen_model = model or (
            self.config.effective_vision_model if image_bytes else self.config.model
        )
        try:
            response = await client.chat.completions.create(
                model=chosen_model,
                messages=self._image_messages(messages, image_bytes),
                temperature=self.config.temperature,
                response_format=self._response_format(),
            )
        except Exception as exc:
            raise LLMError(f"LLM extraction failed: {exc}") from exc
        content = response.choices[0].message.content or ""
        try:
            draft = TransactionDraft.model_validate_json(_strip_fences(content))
        except Exception as exc:
            raise LLMError(f"LLM returned an invalid TransactionDraft: {exc}") from exc
        return draft, _usage(response)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
    ) -> LLMReply:
        client = self._ensure_client()
        kwargs: dict[str, Any] = {
            "model": model or self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
        }
        if tools is not None:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        try:
            response = await client.chat.completions.create(**kwargs)
        except Exception as exc:
            raise LLMError(f"LLM chat failed: {exc}") from exc
        message = response.choices[0].message
        calls: list[ToolCall] = []
        for raw_call in getattr(message, "tool_calls", None) or []:
            try:
                arguments = json.loads(raw_call.function.arguments or "{}")
            except json.JSONDecodeError:
                arguments = {}
            calls.append(
                ToolCall(
                    id=raw_call.id or f"call_{len(calls)}",
                    name=raw_call.function.name,
                    arguments=arguments if isinstance(arguments, dict) else {},
                )
            )
        return LLMReply(
            content=message.content or "",
            tool_calls=calls,
            usage=_usage(response),
            raw=response,
        )
