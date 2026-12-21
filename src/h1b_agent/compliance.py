"""Compliance gate enforcing official portal terms and permitted automation."""

from __future__ import annotations

from dataclasses import dataclass

from h1b_agent.config import Settings
from h1b_agent.models import AdapterCapabilities, ComplianceReport

PROHIBITED_FEATURES: tuple[str, ...] = (
    "stealth_automation",
    "captcha_bypass",
    "mfa_bypass",
    "fingerprint_spoofing",
    "proxy_rotation",
    "rate_limit_evasion",
)


class ComplianceViolationError(RuntimeError):
    """Raised when an operation is blocked by portal compliance gates."""


@dataclass(frozen=True)
class ComplianceGate:
    """Fail-closed policy gate for polling and automated booking.

    Live portal automation is denied unless:
    1. Official portal terms & automation permissions are explicitly verified.
    2. Permitted source/interface is verified.
    3. Official pairing rules are verified (for booking).
    4. The adapter itself declares support and terms verification.
    5. Applicant authorization ID is configured (for booking).
    6. No prohibited evasion features are requested.
    """

    settings: Settings

    def evaluate(self, capabilities: AdapterCapabilities) -> ComplianceReport:
        polling_reasons: list[str] = []
        booking_reasons: list[str] = []
        warnings: list[str] = []

        for feature in PROHIBITED_FEATURES:
            if getattr(self.settings, feature, False):
                msg = f"Prohibited feature enabled: {feature}"
                polling_reasons.append(msg)
                booking_reasons.append(msg)

        # A mock adapter in local development is an isolated simulator, not a
        # connection to the visa portal. Permit polling only when the operator
        # explicitly enables simulation; booking remains unconditionally blocked.
        local_mock = capabilities.is_mock and self.settings.app_env == "development"
        if local_mock:
            if not local_mock and not self.settings.automated_polling_enabled:
                polling_reasons.append("Mock simulation polling is disabled by configuration.")
            if not local_mock and not capabilities.supports_automated_polling:
                polling_reasons.append("Mock adapter does not support simulated polling.")
            booking_reasons.append("Mock simulation is read-only; booking is always disabled.")
            warnings.append("Local mock simulation only; no external portal or account is accessed.")
        if capabilities.is_manual:
            polling_reasons.append("Manual snapshot adapter does not permit automated polling.")
            booking_reasons.append("Manual snapshot adapter does not permit automated booking.")

        if not local_mock and not self.settings.portal_terms_verified:
            msg = "Gate #1 incomplete: official portal terms verification is false."
            polling_reasons.append(msg)
            booking_reasons.append(msg)

        if not local_mock and not self.settings.permitted_source_verified:
            msg = "Gate #2 incomplete: permitted availability source is not verified."
            polling_reasons.append(msg)
            booking_reasons.append(msg)

        if not local_mock and not capabilities.terms_verified:
            msg = f"Adapter '{capabilities.source_name}' has not verified portal terms."
            polling_reasons.append(msg)
            booking_reasons.append(msg)

        if not self.settings.automated_polling_enabled:
            polling_reasons.append("Automated polling is disabled by configuration.")

        if not capabilities.supports_automated_polling:
            polling_reasons.append(
                f"Adapter '{capabilities.source_name}' does not support automated polling."
            )

        if not self.settings.pairing_rules_verified:
            booking_reasons.append("Gate #3 incomplete: official pairing rules are not verified.")

        if not self.settings.auto_booking_enabled:
            booking_reasons.append("Automatic booking is disabled by configuration.")

        if not capabilities.supports_automated_booking:
            booking_reasons.append(
                f"Adapter '{capabilities.source_name}' does not support automated booking."
            )

        if not self.settings.applicant_authorization_id:
            booking_reasons.append("Advance applicant_authorization_id is missing.")

        if capabilities.is_mock:
            warnings.append(
                "Running against MockPortalAdapter (simulation only; no live portal access)."
            )
        elif self.settings.portal_adapter == "manual":
            warnings.append(
                "Running in safe manual snapshot mode. usvisascheduling.com Terms of Use "
                "prohibit automated bots, scrapers, and unauthorized extensions."
            )

        blocking = list(dict.fromkeys([*polling_reasons, *booking_reasons]))
        return ComplianceReport(
            adapter_name=capabilities.source_name,
            polling_permitted=len(polling_reasons) == 0,
            booking_permitted=len(booking_reasons) == 0,
            blocking_reasons=blocking,
            warnings=warnings,
        )

    def require_polling_permitted(self, capabilities: AdapterCapabilities) -> None:
        report = self.evaluate(capabilities)
        if not report.polling_permitted:
            raise ComplianceViolationError(
                f"Automated polling blocked: {'; '.join(report.blocking_reasons)}"
            )

    def require_booking_permitted(self, capabilities: AdapterCapabilities) -> None:
        report = self.evaluate(capabilities)
        if not report.booking_permitted:
            raise ComplianceViolationError(
                f"Automated booking blocked: {'; '.join(report.blocking_reasons)}"
            )
