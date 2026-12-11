"""Environment configuration.

All configuration enters the system through this module. Nothing else in the
codebase should call `os.environ` directly — that keeps required variables
centrally validated and makes it possible to see, in one place, every piece
of external configuration the platform depends on.

Secrets (API keys, database credentials) are read from the environment /
`.env` and are never given defaults that look like real values, so a missing
secret fails fast at startup instead of silently degrading.
"""

from __future__ import annotations

import re
from functools import lru_cache
from ipaddress import ip_address
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["development", "test", "production"]

SEC_CONTACT_PLACEHOLDER = "<CONTACT_EMAIL>"
"""Left in .env.example on purpose: ingestion refuses to run until it is replaced."""
_SEC_CONTACT = re.compile(r"\S+\s+\S+@[^\s@]+\.[^\s@]+")
AIProviderName = Literal["claude", "local", "none"]
MarketDataProviderName = Literal["null", "other"]


class Settings(BaseSettings):
    """Validated process configuration, loaded once and shared read-only.

    Values are read from environment variables prefixed with ``IBI_`` (except
    ``ANTHROPIC_API_KEY``, which follows the SDK's own convention so it can be
    shared with other Anthropic tooling), falling back to a local ``.env``
    file if present. See .env.example for the full list and documentation of
    each variable.
    """

    model_config = SettingsConfigDict(
        env_prefix="IBI_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    environment: Environment = "development"

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "console"] = "console"

    database_url: str = Field(
        default="postgresql+psycopg://ibi:ibi@localhost:5432/ibi_dev",
        description="SQLAlchemy/psycopg connection URL.",
    )

    ai_provider: AIProviderName = "none"
    ai_model_low: str | None = None
    ai_model_standard: str | None = None
    ai_model_high: str | None = None
    ai_monthly_budget_usd: float | None = None

    market_data_provider: MarketDataProviderName = "null"
    market_data_api_key: SecretStr | None = None

    anthropic_api_key: SecretStr | None = Field(default=None, alias="ANTHROPIC_API_KEY")

    raw_data_dir: str = Field(
        default="data/raw",
        description=(
            "Local directory immutable raw source snapshots are archived to "
            "(see ibi.data_engine.sec_edgar.ingest). Runtime data, not source "
            "code — gitignored."
        ),
    )

    telegram_bot_token: SecretStr | None = None
    telegram_chat_ids: SecretStr | None = None
    telegram_watchlist: str | None = None
    telegram_timezone: str = "UTC"
    telegram_send_at: str = "07:30"
    telegram_lookback_days: int = Field(default=7, ge=1, le=30)

    @field_validator("telegram_bot_token")
    @classmethod
    def validate_bot_token(cls, value):
        if value is not None and not re.fullmatch(
            r"[0-9]+:[A-Za-z0-9_-]+", value.get_secret_value()
        ):
            raise ValueError("Invalid Telegram token")
        return value

    @field_validator("telegram_chat_ids")
    @classmethod
    def validate_recipients(cls, value):
        if value is not None:
            ids = [item.strip() for item in value.get_secret_value().split(",")]
            if (
                not 1 <= len(ids) <= 2
                or len(set(ids)) != len(ids)
                or not all(re.fullmatch(r"[1-9][0-9]{0,18}", i) for i in ids)
            ):
                raise ValueError("Expected one or two distinct private chat identifiers")
            return SecretStr(",".join(ids))
        return value

    @field_validator("telegram_watchlist")
    @classmethod
    def validate_watchlist(cls, value):
        if value is None or not value.strip():
            return None
        items = list(dict.fromkeys(i.strip().upper() for i in value.split(",")))
        if not 1 <= len(items) <= 25 or not all(
            re.fullmatch(r"(?:CIK)?[0-9]{1,10}|[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*", i)
            and len(i) <= 32
            for i in items
        ):
            raise ValueError("Expected 1–25 tickers or CIKs")
        return ",".join(items)

    @field_validator("telegram_timezone")
    @classmethod
    def validate_zone(cls, value):
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError:
            raise ValueError("Unknown Telegram timezone") from None
        return value

    @field_validator("telegram_send_at")
    @classmethod
    def validate_time(cls, value):
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError("Expected HH:MM local time")
        return value

    deployment: Literal["local", "container"] = "local"
    api_host: str = "127.0.0.1"

    @model_validator(mode="after")
    def validate_api_binding(self) -> Settings:
        if self.api_host == "0.0.0.0" and self.deployment == "container":
            return self
        if not ip_address(self.api_host).is_loopback:
            raise ValueError(
                "IBI_API_HOST must be loopback, or 0.0.0.0 with IBI_DEPLOYMENT=container"
            )
        return self

    api_port: int = Field(default=8000, description="Local port for `python -m ibi.api`.")

    sec_user_agent: str | None = Field(
        default=None,
        description=(
            "Required by SEC's fair-access policy for all EDGAR API requests: "
            "'Organization Name contact@domain.com'. Not a secret, but must be "
            "a real, honest contact — SEC may log and use it to reach the requester."
        ),
    )

    def require_sec_user_agent(self) -> str:
        """Fail loudly, at the call site that needs it, if unset — never
        send SEC a generic/browser-mimicking User-Agent (see SECURITY.md)."""
        value = (self.sec_user_agent or "").strip()
        if not value:
            raise RuntimeError(
                "IBI_SEC_USER_AGENT is not set. SEC requires a descriptive "
                "User-Agent ('Organization Name contact@domain.com') on every "
                "EDGAR API request; see .env.example."
            )
        if SEC_CONTACT_PLACEHOLDER in value or not _SEC_CONTACT.search(value):
            raise RuntimeError(
                "IBI_SEC_USER_AGENT must name the organization and include a real, "
                f"monitored contact email (replace {SEC_CONTACT_PLACEHOLDER}); "
                "see .env.example."
            )
        return value

    @field_validator("ai_monthly_budget_usd")
    @classmethod
    def _budget_must_be_non_negative(cls, value: float | None) -> float | None:
        if value is not None and value < 0:
            raise ValueError("ai_monthly_budget_usd must be >= 0")
        return value

    def require_anthropic_api_key(self) -> SecretStr:
        """Fail loudly, at the call site that needs it, if the key is absent.

        Deliberately not called at import time: most of the codebase (and all
        deterministic financial computation) must be usable with
        ``IBI_AI_PROVIDER=none`` and no key configured at all.
        """
        if self.ai_provider != "claude":
            raise RuntimeError(
                "ANTHROPIC_API_KEY was requested but IBI_AI_PROVIDER is "
                f"'{self.ai_provider}', not 'claude'."
            )
        if self.anthropic_api_key is None:
            raise RuntimeError("IBI_AI_PROVIDER=claude but ANTHROPIC_API_KEY is not set.")
        return self.anthropic_api_key


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings singleton.

    Cached so validation happens once; tests that need different
    configuration should call ``get_settings.cache_clear()`` after
    monkeypatching the environment, rather than constructing ``Settings()``
    ad hoc around the codebase.
    """
    return Settings()
