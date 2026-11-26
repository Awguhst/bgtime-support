"""Configuration, read from environment variables (and from a .env file for local runs).

Every setting is documented in .env.example. Missing required values fail at startup, not on the
first request.
"""
from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    # Claude
    anthropic_api_key: SecretStr
    anthropic_model: str = "claude-haiku-5-5"
    screenshot_model: str = ""  # empty: the chat model reads the screenshots too
    claude_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    anthropic_timeout_s: float = 60.0
    anthropic_max_retries: int = 2
    max_tokens: int = 1200  # the model's thinking counts too; a truncated reply is retried once with twice this
    max_tool_rounds: int = 3

    # Who may call the API: comma-separated keys; every caller presents one (X-API-Key or Bearer).
    # Empty: no authentication (only while testing on a private network).
    api_keys: str = ""
    cors_origins: str = ""  # comma-separated origins allowed to call the API from a browser; empty: none

    # Customer account: your backend sends it with the request ("customer"). The bot fetches nothing itself.
    # testing: MOCK_CUSTOMERS=true, a generated set of customers looked up by customer_id (also served at
    # /debug/customers) so the debug console can switch between them.
    mock_customers: bool = False

    # bgtime.tv public site: show search and the live channel list
    bgtime_site_url: str = "https://bgtime.tv"
    bgtime_search_ip: str = "34.106.208.213"  # fallback viewer IP for the search: any public IP outside Bulgaria
    site_timeout_s: float = 15.0
    channel_list_ttl_s: int = 3600

    # Limits
    max_history: int = 20  # messages of the conversation passed to Claude
    max_message_chars: int = 4000
    max_images_per_message: int = 4
    max_image_bytes: int = 5 * 1024 * 1024  # the API limit per image
    max_body_bytes: int = 30 * 1024 * 1024
    max_concurrent_chats: int = 32  # per worker process; more requests wait

    # Operations
    debug_ui: bool = False  # serve the debug console at /debug (never in production)
    docs_enabled: bool = True  # OpenAPI docs at /docs and /redoc
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"
    context_dir: Path = BASE_DIR / "context"
    static_dir: Path = BASE_DIR / "static"
    # Where the debug console keeps its conversation history (DEBUG_UI=true only). Empty: memory only.
    data_dir: Path | None = BASE_DIR / "data"
    debug_history_limit: int = 300  # conversations kept; the oldest are dropped

    @field_validator("data_dir", mode="before")
    @classmethod
    def _empty_is_none(cls, value):
        return None if value in ("", None) else value

    @field_validator("bgtime_site_url")
    @classmethod
    def _no_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("api_keys")
    @classmethod
    def _keys_long_enough(cls, value: str) -> str:
        keys = [k.strip() for k in value.split(",") if k.strip()]
        if any(len(k) < 16 for k in keys):
            raise ValueError("every API key must be at least 16 characters long")
        return value

    @field_validator("bgtime_search_ip")
    @classmethod
    def _valid_ip(cls, value: str) -> str:
        ipaddress.ip_address(value.strip())
        return value.strip()

    @property
    def api_key_set(self) -> frozenset[str]:
        return frozenset(k.strip() for k in self.api_keys.split(",") if k.strip())

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def screenshot_model_name(self) -> str:
        return self.screenshot_model.strip() or self.anthropic_model
