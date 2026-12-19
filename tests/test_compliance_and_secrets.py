"""Tests for ComplianceGate, prohibited feature guards, and secret redaction."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from h1b_agent.adapters.manual_portal import ManualSnapshotAdapter
from h1b_agent.adapters.mock_portal import MockPortalAdapter
from h1b_agent.compliance import ComplianceGate, ComplianceViolationError
from h1b_agent.config import Settings
from h1b_agent.logging_setup import REDACTED, redact_text, redact_value


def test_default_settings_fail_closed_for_live_automation() -> None:
    settings = Settings()
    gate = ComplianceGate(settings)
    manual = ManualSnapshotAdapter()
    report = gate.evaluate(manual.capabilities)

    assert settings.portal_adapter == "manual"
    assert not report.polling_permitted
    assert not report.booking_permitted
    assert len(report.blocking_reasons) >= 3

    with pytest.raises(ComplianceViolationError):
        gate.require_polling_permitted(manual.capabilities)
    with pytest.raises(ComplianceViolationError):
        gate.require_booking_permitted(manual.capabilities)


@pytest.mark.parametrize(
    "flag",
    [
        "stealth_automation",
        "captcha_bypass",
        "mfa_bypass",
        "fingerprint_spoofing",
        "proxy_rotation",
        "rate_limit_evasion",
    ],
)
def test_prohibited_flags_are_rejected(flag: str) -> None:
    with pytest.raises(ValidationError, match="Prohibited automation controls"):
        Settings(**{flag: True})


def test_mock_adapter_still_blocked_without_authorization_id() -> None:
    settings = Settings(
        portal_adapter="mock",
        portal_terms_verified=True,
        permitted_source_verified=True,
        pairing_rules_verified=True,
        automated_polling_enabled=True,
        auto_booking_enabled=True,
        applicant_authorization_id=None,
    )
    gate = ComplianceGate(settings)
    report = gate.evaluate(MockPortalAdapter().capabilities)
    assert report.polling_permitted
    assert not report.booking_permitted


def test_secret_redaction_strips_sensitive_keys_and_tokens() -> None:
    payload = {
        "user": "applicant",
        "password": "super-secret-password",
        "security_answer_1": "fluffy",
        "otp": "123456",
        "nested": {"session_token": "tok-abc", "safe": "ok"},
    }
    cleaned = redact_value(payload)
    assert cleaned["password"] == REDACTED
    assert cleaned["security_answer_1"] == REDACTED
    assert cleaned["otp"] == REDACTED
    assert cleaned["nested"]["session_token"] == REDACTED
    assert cleaned["nested"]["safe"] == "ok"

    msg = "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.xyz and bot 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789"
    redacted_msg = redact_text(msg)
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted_msg
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789" not in redacted_msg
