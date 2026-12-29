from pathlib import Path
import re

import requests
from config import Settings


def normalize_whatsapp_recipient(value: str) -> str:
    """Normalize a mobile number for the WhatsApp API.

    Saudi numbers may be supplied as 05xxxxxxxx, 5xxxxxxxx,
    +9665xxxxxxxx, or 009665xxxxxxxx. They are converted to
    9665xxxxxxxx. Existing WhatsApp IDs containing '@' are preserved.
    """
    recipient = (value or "").strip()
    if "@" in recipient:
        return recipient

    digits = re.sub(r"\D", "", recipient)
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 10 and digits.startswith("05"):
        digits = "966" + digits[1:]
    elif len(digits) == 9 and digits.startswith("5"):
        digits = "966" + digits

    if not (9 <= len(digits) <= 15):
        raise ValueError(
            "WATS_TO must be a valid mobile number, for example 9665xxxxxxxx."
        )
    return digits


def _masked_recipient(recipient: str) -> str:
    digits = re.sub(r"\D", "", recipient)
    return f"****{digits[-4:]}" if len(digits) >= 4 else "****"


def send_whatsapp_text(settings: Settings, text: str) -> None:
    if not settings.whatsapp_enabled:
        return
    recipient = normalize_whatsapp_recipient(settings.wats_to)
    headers = {
        "Authorization": f"Bearer {settings.wats_api_token}",
        "Content-Type": "application/json",
    }
    payload = {"to": recipient, "message": text}
    response = requests.post(settings.wats_api_url, headers=headers, json=payload, timeout=60)
    response.raise_for_status()
    print(f"WhatsApp text sent to {_masked_recipient(recipient)}")


def send_whatsapp_media(settings: Settings, message: str, media_path: Path) -> None:
    if not settings.whatsapp_enabled:
        return
    recipient = normalize_whatsapp_recipient(settings.wats_to)
    headers = {"Authorization": f"Bearer {settings.wats_api_token}"}
    with media_path.open("rb") as f:
        files = {"media": (media_path.name, f, "application/pdf")}
        data = {"to": recipient, "message": message}
        response = requests.post(settings.wats_api_url, headers=headers, data=data, files=files, timeout=120)
    response.raise_for_status()
    print(f"WhatsApp PDF sent to {_masked_recipient(recipient)}: {media_path}")
