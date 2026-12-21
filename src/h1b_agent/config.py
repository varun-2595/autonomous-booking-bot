"""Configuration for the compliance-gated H-1B appointment agent."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_LOCATIONS: tuple[str, ...] = (
    "Chennai",
    "Hyderabad",
    "Mumbai",
    "Kolkata",
    "New Delhi",
)

IST = ZoneInfo("Asia/Kolkata")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="H1B_AGENT_",
        extra="ignore",
    )

    # Core environment
    app_env: Literal["development", "staging", "production"] = "development"
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    timezone: str = "Asia/Kolkata"
    database_url: str = "sqlite:///./data/h1b_agent.db"
    redis_url: str | None = None
    secrets_provider: Literal["env", "aws"] = "env"
    aws_region: str = "ap-south-1"
    aws_secret_name: str = "h1b-appointment-agent/runtime"

    # Portal adapter selection (default: safe human-in-the-loop manual snapshot mode)
    portal_adapter: Literal["manual", "mock"] = "manual"
    portal_name: str = "usvisascheduling.com"
    search_locations: list[str] = Field(default_factory=lambda: list(DEFAULT_LOCATIONS))
    search_horizon_days: int = Field(default=60, ge=1, le=365)

    # Compliance & authorization gates (fail-closed by default)
    portal_terms_verified: bool = False
    permitted_source_verified: bool = False
    pairing_rules_verified: bool = False
    automated_polling_enabled: bool = False
    auto_booking_enabled: bool = False
    applicant_authorization_id: str | None = None
    authorized_operator_ids: list[str] = Field(default_factory=lambda: ["operator"])

    # Pairing rules (configurable; do not hardcode unverified portal assumptions)
    ofc_must_precede_consular: bool = True
    allow_cross_city_pairing: bool = True
    min_gap_hours: int = Field(default=24, ge=0)
    max_gap_days: int = Field(default=30, ge=0)
    prefer_same_centre: bool = True
    allowed_consular_locations: list[str] = Field(default_factory=lambda: list(DEFAULT_LOCATIONS))
    allowed_ofc_locations: list[str] = Field(default_factory=lambda: list(DEFAULT_LOCATIONS))

    # Monitoring schedule (community-reported heuristics; strictly gated)
    priority_window_prep_minutes: list[int] = Field(default_factory=list)  # deprecated; no forced login/prep
    priority_window_check_minutes: list[int] = Field(default_factory=lambda: [26, 56])
    monitoring_tick_seconds: int = Field(default=15, ge=5, le=300)
    random_check_min_interval_seconds: int = Field(default=900, ge=60)
    random_check_max_interval_seconds: int = Field(default=1800, ge=60)
    rate_limit_default_cooldown_seconds: int = Field(default=3600, ge=60)
    max_requests_per_hour: int = Field(default=12, ge=1, le=120)

    # Distributed lock settings
    booking_lock_ttl_seconds: int = Field(default=300, ge=30)
    booking_lock_owner_prefix: str = "h1b-worker"

    # Session & watchdog settings
    session_max_idle_seconds: int = Field(default=900, ge=60)
    watchdog_interval_seconds: int = Field(default=60, ge=10)
    scan_tick_interval_seconds: int = Field(default=60, ge=30)
    watchdog_stall_threshold_seconds: int = Field(default=300, ge=30)
    watchdog_missed_window_seconds: int = Field(default=600, ge=60)
    watchdog_max_restart_attempts: int = Field(default=3, ge=1)

    # Evidence storage (encrypted, compressed, deduplicated, retained)
    evidence_dir: str = "./data/evidence"
    evidence_encryption_key: str | None = None
    evidence_retention_days: int = Field(default=30, ge=1, le=365)
    evidence_max_bytes_per_file: int = Field(default=5 * 1024 * 1024, ge=1024)

    # Notifications & daily report
    daily_report_hour: int = Field(default=23, ge=0, le=23)
    daily_report_minute: int = Field(default=59, ge=0, le=59)
    notification_dedup_window_seconds: int = Field(default=1800, ge=0)
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_webhook_secret: str | None = None
    authorized_telegram_user_ids: list[str] = Field(default_factory=list)
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_sender: str | None = None
    email_recipients: list[str] = Field(default_factory=list)

    # Explicit prohibited-capability guards (always rejected if True)
    stealth_automation: bool = False
    captcha_bypass: bool = False
    mfa_bypass: bool = False
    fingerprint_spoofing: bool = False
    proxy_rotation: bool = False
    rate_limit_evasion: bool = False

    # Admin API auth token (optional in local dev; recommended in staging/prod)
    admin_api_token: str | None = None

    @model_validator(mode="after")
    def validate_invariants(self) -> Settings:
        if self.random_check_max_interval_seconds < self.random_check_min_interval_seconds:
            raise ValueError(
                "random_check_max_interval_seconds must be >= random_check_min_interval_seconds"
            )
        prohibited = [
            name
            for name in (
                "stealth_automation",
                "captcha_bypass",
                "mfa_bypass",
                "fingerprint_spoofing",
                "proxy_rotation",
                "rate_limit_evasion",
            )
            if getattr(self, name)
        ]
        if prohibited:
            raise ValueError(f"Prohibited automation controls requested: {', '.join(prohibited)}")
        if self.app_env == "production" and not self.admin_api_token:
            raise ValueError("admin_api_token is required in production")
        if self.telegram_bot_token and (
            not self.telegram_chat_id
            or not self.telegram_webhook_secret
            or not self.authorized_telegram_user_ids
        ):
            raise ValueError(
                "Telegram requires chat_id, webhook_secret, and authorized_telegram_user_ids"
            )
        return self

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def horizon_delta(self) -> timedelta:
        return timedelta(days=self.search_horizon_days)
