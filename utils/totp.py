from __future__ import annotations

import base64
import re
import time
from urllib.parse import parse_qs, urlparse

import pyotp


def normalize_totp_secret(raw: str) -> str | None:
    """Extract and validate a Base32 TOTP secret (or otpauth:// URI).

    Returns normalized uppercase Base32 secret without padding spaces,
    or None if invalid.
    """
    text = raw.strip()
    if not text:
        return None

    if text.lower().startswith("otpauth://"):
        parsed = urlparse(text)
        secret_vals = parse_qs(parsed.query).get("secret")
        if not secret_vals:
            return None
        text = secret_vals[0]

    cleaned = re.sub(r"[\s\-]+", "", text).upper()
    if not cleaned:
        return None

    # Validate Base32 decoding with padding
    padding = "=" * ((8 - len(cleaned) % 8) % 8)
    try:
        decoded = base64.b32decode(cleaned + padding, casefold=True)
    except Exception:
        return None

    if len(decoded) < 5:
        return None

    # Ensure pyotp can construct it cleanly
    try:
        pyotp.TOTP(cleaned).now()
    except Exception:
        return None

    return cleaned


def generate_totp_code(secret: str, interval: int = 30) -> tuple[str, int]:
    """Generate the current TOTP code and remaining validity seconds."""
    totp = pyotp.TOTP(secret, interval=interval)
    now = time.time()
    code = totp.at(now)
    remaining = interval - int(now % interval)
    return code, remaining
