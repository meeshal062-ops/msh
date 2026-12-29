import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def _get(name: str, default: str = "") -> str:
    # GitHub Actions passes a missing secret as an empty string. Treat a
    # blank value the same as a missing one so defaults still apply.
    value = os.getenv(name, "").strip()
    return value or default


def _bool(name: str, default: str = "false") -> bool:
    return _get(name, default).lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class Settings:
    # إعدادات Syrve
    syrve_url: str = _get("SYRVE_URL", "https://half-million-co.syrve.app/storeops/index.html#/rgm/dashboard/185485")
    syrve_username: str = _get("SYRVE_USERNAME")
    syrve_password: str = _get("SYRVE_PASSWORD")
    syrve_report_url: str = _get("SYRVE_REPORT_URL")
    syrve_main_menu_text: str = _get("SYRVE_MAIN_MENU_TEXT", "Routine Restaurant Ope")
    syrve_reports_section_text: str = _get("SYRVE_REPORTS_SECTION_TEXT", "التقارير")
    syrve_report_name: str = _get("SYRVE_REPORT_NAME", "Key Metrics")
    branch_codes: str = _get("BRANCH_CODES", "B60,B63,B45,B26,B105")
    report_date_mode: str = _get("REPORT_DATE_MODE", "yesterday")
    sales_target: float = float(_get("SALES_TARGET", "67059") or "67059")
    report_delivery_mode: str = _get("REPORT_DELIVERY_MODE", "external").strip().lower()

    # إعدادات البريد الإلكتروني
    email_enabled: bool = _bool("EMAIL_ENABLED", "false")
    email_fallback_enabled: bool = _bool("EMAIL_FALLBACK_ENABLED", "false")
    smtp_host: str = _get("SMTP_HOST")
    smtp_port: int = int(_get("SMTP_PORT", "587") or "587")
    smtp_username: str = _get("SMTP_USERNAME")
    smtp_password: str = _get("SMTP_PASSWORD")
    email_from: str = _get("EMAIL_FROM")
    email_to: str = _get("EMAIL_TO")

    # إعدادات الواتساب
    whatsapp_enabled: bool = _bool("WHATSAPP_ENABLED", "true")
    wats_api_url: str = _get("WATS_API_URL", "https://wats-saas.duckdns.org/api/v1/send")
    wats_api_token: str = _get("WATS_API_TOKEN")
    wats_to: str = _get("WATS_TO")


def validate(settings: Settings) -> None:
    if settings.report_delivery_mode not in {"external", "muse"}:
        raise RuntimeError("REPORT_DELIVERY_MODE must be 'external' or 'muse'.")

    if settings.report_delivery_mode != "muse" and not settings.whatsapp_enabled and not settings.email_enabled:
        raise RuntimeError(
            "No primary delivery channel is enabled. Enable WhatsApp or email; "
            "email fallback alone cannot deliver the report."
        )

    missing = []
    for key in ["syrve_url", "syrve_username", "syrve_password", "branch_codes"]:
        if not getattr(settings, key):
            missing.append(key.upper())

    if settings.whatsapp_enabled:
        for key in ["wats_api_url", "wats_api_token", "wats_to"]:
            if not getattr(settings, key):
                missing.append(key.upper())

    if settings.email_enabled or settings.email_fallback_enabled:
        for key in ["smtp_host", "smtp_username", "smtp_password", "email_from", "email_to"]:
            if not getattr(settings, key):
                missing.append(key.upper())

    if missing:
        raise RuntimeError("Missing required settings/secrets: " + ", ".join(missing))
