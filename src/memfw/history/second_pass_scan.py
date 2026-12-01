"""Optional second-pass line scanner adapter for ``detect-secrets`` (L1-projection).

This adapter never downloads packages, never calls external binaries, and never
echoes raw secret values in findings, results, or errors. When ``detect-secrets``
is absent and no custom ``line_scanner`` is injected, scanning fails closed to
an explicit ``status="unavailable"`` result with
``reason="detect_secrets_not_installed"``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any, Final, Literal

LineScanner = Callable[[str], Iterable[Any]]

ALLOWED_DETECTOR_TYPES: Final[frozenset[str]] = frozenset(
    {
        "Artifactory Credentials",
        "AWS Access Key",
        "Azure Storage Account access key",
        "Base64 High Entropy String",
        "Basic Auth Credentials",
        "Cloudant Credentials",
        "Discord Bot Token",
        "GitHub Token",
        "GitLab Token",
        "Hex High Entropy String",
        "IBM Cloud IAM Key",
        "IBM COS HMAC Credentials",
        "Public IP (ipv4)",
        "JSON Web Token",
        "Mailchimp Access Key",
        "NPM tokens",
        "OpenAI Token",
        "Private Key",
        "PyPI Token",
        "Secret Keyword",
        "SendGrid API Key",
        "Slack Token",
        "SoftLayer Credentials",
        "Square OAuth Secret",
        "Stripe Access Key",
        "Telegram Bot Token",
        "Twilio API Key",
    }
)


@dataclass(frozen=True, slots=True)
class DetectSecretsFinding:
    """Line-level second-pass finding (never stores raw secret text)."""

    line_number: int
    detector_type: str
    is_verified: bool = False


@dataclass(frozen=True, slots=True)
class SecondPassResult:
    """Outcome of the optional ``detect-secrets`` second-pass scan."""

    status: Literal["ok", "findings", "unavailable", "error"]
    reason: str | None = None
    findings: tuple[DetectSecretsFinding, ...] = ()
    lines_scanned: int = 0

    @property
    def available(self) -> bool:
        return self.status in {"ok", "findings"}

    @property
    def ok(self) -> bool:
        return self.status == "ok"


SettingsFactory = Callable[[], AbstractContextManager[Any]]


def _resolve_builtin_scanner() -> tuple[LineScanner, SettingsFactory]:
    from detect_secrets.core.scan import (  # type: ignore[import-not-found]
        scan_line as ds_scan_line,
    )
    from detect_secrets.settings import (  # type: ignore[import-not-found]
        default_settings as ds_default_settings,
    )

    if not callable(ds_scan_line) or not callable(ds_default_settings):
        raise ImportError("detect_secrets_api_mismatch")
    return ds_scan_line, ds_default_settings


def detect_secrets_available() -> bool:
    """Return True when the optional ``detect-secrets`` scanner API is importable."""

    try:
        _resolve_builtin_scanner()
    except Exception:
        return False
    return True


def _safe_detector_type(raw_type: Any) -> str:
    candidate = str(raw_type or "").strip()
    if candidate in ALLOWED_DETECTOR_TYPES:
        return candidate
    return "unknown_detector"


def _normalize_finding(line_number: int, raw: Any) -> DetectSecretsFinding:
    if isinstance(raw, DetectSecretsFinding):
        return DetectSecretsFinding(
            line_number=line_number,
            detector_type=_safe_detector_type(raw.detector_type),
            is_verified=bool(raw.is_verified),
        )
    if isinstance(raw, Mapping):
        raw_type = raw.get("detector_type") or raw.get("type")
        return DetectSecretsFinding(
            line_number=line_number,
            detector_type=_safe_detector_type(raw_type),
            is_verified=bool(raw.get("is_verified", False)),
        )
    if isinstance(raw, str):
        return DetectSecretsFinding(
            line_number=line_number,
            detector_type=_safe_detector_type(raw),
            is_verified=False,
        )
    raw_type = getattr(raw, "detector_type", None) or getattr(raw, "type", None)
    return DetectSecretsFinding(
        line_number=line_number,
        detector_type=_safe_detector_type(raw_type),
        is_verified=bool(getattr(raw, "is_verified", False)),
    )


def scan_lines_with_detect_secrets(
    text: str,
    *,
    line_scanner: LineScanner | None = None,
) -> SecondPassResult:
    """Scan ``text`` line by line (1-based ``\\n`` lines) with ``detect-secrets``.

    When ``line_scanner`` is ``None`` and ``detect-secrets`` is not installed,
    returns ``SecondPassResult(status="unavailable",
    reason="detect_secrets_not_installed", findings=(), lines_scanned=0)`` rather
    than treating an unavailable check as clean.
    """

    if line_scanner is not None:
        if not text:
            return SecondPassResult(status="ok", reason=None, findings=(), lines_scanned=0)
        scanner: LineScanner = line_scanner
        settings_factory: SettingsFactory | None = None
    else:
        try:
            scanner, settings_factory = _resolve_builtin_scanner()
        except ImportError:
            return SecondPassResult(
                status="unavailable",
                reason="detect_secrets_not_installed",
                findings=(),
                lines_scanned=0,
            )
        except Exception:
            return SecondPassResult(
                status="error",
                reason="detect_secrets_scan_error",
                findings=(),
                lines_scanned=0,
            )
        if not text:
            return SecondPassResult(status="ok", reason=None, findings=(), lines_scanned=0)

    lines = text.split("\n")
    if len(lines) > 1 and lines[-1] == "":
        lines.pop()

    findings: list[DetectSecretsFinding] = []
    scanned = 0
    try:
        context: AbstractContextManager[Any] = (
            settings_factory() if settings_factory is not None else nullcontext()
        )
        with context:
            for line_number, raw_line in enumerate(lines, start=1):
                scanned = line_number
                line = raw_line.removesuffix("\r")
                if not line:
                    continue
                for item in scanner(line):
                    findings.append(_normalize_finding(line_number, item))
    except Exception:
        return SecondPassResult(
            status="error",
            reason="detect_secrets_scan_error",
            findings=tuple(findings),
            lines_scanned=scanned,
        )

    if findings:
        return SecondPassResult(
            status="findings",
            reason=None,
            findings=tuple(findings),
            lines_scanned=scanned,
        )
    return SecondPassResult(status="ok", reason=None, findings=(), lines_scanned=scanned)
