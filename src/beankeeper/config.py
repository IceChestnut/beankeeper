"""Configuration loading with strict, explicit contracts.

Secrets are read from environment variables through ``${VAR}`` or
``${VAR:-default}`` placeholders. A missing variable becomes an empty string;
the LLM call itself fails with a clear message if a key is actually required.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ConfigError(RuntimeError):
    pass


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            name = match.group(1)
            default = match.group(2)
            if name in os.environ:
                return os.environ[name]
            return default if default is not None else ""

        return _ENV_RE.sub(repl, value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    return value


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_dir: Path = Path("../data")
    trace_dir: Path = Path("../data/traces")
    sqlite_path: Path = Path("../data/beankeeper.db")
    timezone: str = "Asia/Shanghai"
    members_file: Path = Path("members.yaml")


class GitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    auto_commit: bool = True
    author_name: str = "Beankeeper"
    author_email: str = "beankeeper@localhost"


class LedgerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: Path = Path("../ledger")
    main_file: str = "main.bean"
    transactions_dir: str = "transactions"
    index_file: str = "transactions/index.bean"
    currency: str = "CNY"
    max_future_days: int = 1
    git: GitConfig = Field(default_factory=GitConfig)

    @property
    def main_path(self) -> Path:
        return self.root / self.main_file

    @property
    def index_path(self) -> Path:
        return self.root / self.index_file

    @property
    def transactions_path(self) -> Path:
        return self.root / self.transactions_dir

    def month_path(self, year: int, month: int) -> Path:
        return self.transactions_path / f"{year:04d}-{month:02d}.bean"

    @model_validator(mode="after")
    def _valid(self) -> LedgerConfig:
        if self.max_future_days < 0:
            raise ValueError("ledger.max_future_days must be >= 0")
        if not self.currency:
            raise ValueError("ledger.currency must not be empty")
        return self


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    vision_model: str = ""
    temperature: float = 0.1
    request_timeout: float = 45.0
    max_retries: int = 1
    structured_mode: Literal["json_schema", "json_object"] = "json_schema"

    @property
    def effective_vision_model(self) -> str:
        return self.vision_model or self.model


class BudgetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_max_repair_attempts: int = 1
    query_max_turns: int = 3
    query_max_tool_calls: int = 5
    query_max_tokens: int = 8000
    query_tool_timeout: float = 5.0
    query_deadline: float = 30.0
    max_rows: int = 20

    @model_validator(mode="after")
    def _positive(self) -> BudgetConfig:
        for name in (
            "query_max_turns",
            "query_max_tool_calls",
            "query_max_tokens",
            "max_rows",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.record_max_repair_attempts < 0:
            raise ValueError("record_max_repair_attempts must be >= 0")
        if self.query_tool_timeout <= 0 or self.query_deadline <= 0:
            raise ValueError("query timeouts must be positive")
        return self


class DedupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_minutes: int = 10

    @model_validator(mode="after")
    def _non_negative(self) -> DedupConfig:
        if self.window_minutes < 0:
            raise ValueError("dedup.window_minutes must be >= 0")
        return self


class PendingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ttl_minutes: int = 15

    @model_validator(mode="after")
    def _positive(self) -> PendingConfig:
        if self.ttl_minutes < 1:
            raise ValueError("pending.ttl_minutes must be >= 1")
        return self


class WebhookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = 8080


class AdapterConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str
    client_id: str
    enabled: bool = True


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app: AppConfig = Field(default_factory=AppConfig)
    ledger: LedgerConfig = Field(default_factory=LedgerConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    dedup: DedupConfig = Field(default_factory=DedupConfig)
    pending: PendingConfig = Field(default_factory=PendingConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    adapters: list[AdapterConfig] = Field(default_factory=list)


class IdentityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: str
    client_id: str
    sender_id: str


class MemberConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str
    default_asset_account: str
    aliases: dict[str, str] = Field(default_factory=dict)
    identities: list[IdentityConfig] = Field(default_factory=list)


class MembersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_currency: str = "CNY"
    members: dict[str, MemberConfig]

    @model_validator(mode="after")
    def _unique_identities(self) -> MembersConfig:
        seen: dict[tuple[str, str, str], str] = {}
        for member_id, member in self.members.items():
            if not member.identities:
                raise ValueError(f"member {member_id!r} has no identities")
            for identity in member.identities:
                key = (identity.platform, identity.client_id, identity.sender_id)
                if key in seen:
                    raise ValueError(
                        f"identity {key!r} is assigned to both {seen[key]!r} and {member_id!r}"
                    )
                seen[key] = member_id
        return self

    def resolve(self, platform: str, client_id: str, sender_id: str) -> tuple[str, MemberConfig] | None:
        for member_id, member in self.members.items():
            for identity in member.identities:
                if (
                    identity.platform == platform
                    and identity.client_id == client_id
                    and identity.sender_id == sender_id
                ):
                    return member_id, member
        return None


def _resolve_paths(settings: Settings, config_path: Path) -> Settings:
    base = config_path.resolve().parent

    def absolute(value: Path) -> Path:
        return value if value.is_absolute() else (base / value).resolve()

    settings.app.data_dir = absolute(settings.app.data_dir)
    settings.app.trace_dir = absolute(settings.app.trace_dir)
    settings.app.sqlite_path = absolute(settings.app.sqlite_path)
    settings.app.members_file = absolute(settings.app.members_file)
    settings.ledger.root = absolute(settings.ledger.root)
    return settings


def load_settings(path: str | Path) -> Settings:
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(f"settings file not found: {config_path}")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"settings file must contain a mapping: {config_path}")
    expanded = _expand_env(raw)
    try:
        settings = Settings.model_validate(expanded)
    except Exception as exc:
        raise ConfigError(f"invalid settings in {config_path}: {exc}") from exc
    return _resolve_paths(settings, config_path)


def load_members(path: str | Path) -> MembersConfig:
    members_path = Path(path)
    if not members_path.exists():
        raise ConfigError(f"members file not found: {members_path}")
    try:
        raw = yaml.safe_load(members_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {members_path}: {exc}") from exc
    expanded = _expand_env(raw)
    try:
        return MembersConfig.model_validate(expanded)
    except Exception as exc:
        raise ConfigError(f"invalid members config in {members_path}: {exc}") from exc


def load_all(
    settings_path: str | Path,
    members_path: str | Path | None = None,
) -> tuple[Settings, MembersConfig]:
    settings = load_settings(settings_path)
    members = load_members(members_path or settings.app.members_file)
    if members.default_currency != settings.ledger.currency:
        raise ConfigError(
            "members.default_currency must match ledger.currency "
            f"({members.default_currency!r} != {settings.ledger.currency!r})"
        )
    return settings, members
