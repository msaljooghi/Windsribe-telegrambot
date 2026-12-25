from __future__ import annotations

import html
import re

_DIGIT_MAP = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)


def escape(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


def normalize_digits(text: str) -> str:
    return text.translate(_DIGIT_MAP)


def format_toman(amount: int) -> str:
    return f"{int(amount):,} تومان"


def parse_positive_int(text: str, *, allow_zero: bool = False) -> int | None:
    cleaned = normalize_digits(text).strip()
    cleaned = re.sub(r"[,،_\s]", "", cleaned)
    if not cleaned.isdigit():
        return None
    val = int(cleaned)
    if allow_zero:
        return val if val >= 0 else None
    return val if val > 0 else None


def parse_signed_int(text: str) -> int | None:
    cleaned = normalize_digits(text).strip()
    cleaned = re.sub(r"[,،_\s]", "", cleaned)
    if not cleaned:
        return None
    if cleaned[0] in ("+", "-"):
        if not cleaned[1:].isdigit():
            return None
        return int(cleaned)
    if cleaned.isdigit():
        return int(cleaned)
    return None


def user_display_html(user_id: int, full_name: str, username: str | None = None) -> str:
    name = escape(full_name or "کاربر")
    handle = f" (@{escape(username)})" if username else ""
    return f'<a href="tg://user?id={user_id}">{name}</a>{handle} [<code>{user_id}</code>]'


def render_template(template: str, values: dict[str, str]) -> str:
    """Safely replace known {key} placeholders without failing on arbitrary braces."""
    escaped_template = html.escape(template, quote=False)

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return values[key]
        return match.group(0)

    return re.sub(r"\{([a-zA-Z0-9_]+)\}", _repl, escaped_template)


def parse_account_line(line: str) -> tuple[str, str, str | None] | None:
    """Parse a bulk-import account line.

    Supported formats:
      username|password
      username|password|totp_secret
      username:password (fallback when '|' is not present)
      username:password:totp_secret
    (Extra fields such as a legacy capacity column are ignored.)
    """
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None

    delimiter = "|" if "|" in raw else ":"
    parts = [p.strip() for p in raw.split(delimiter)]
    if len(parts) < 2:
        return None

    username = parts[0]
    password = parts[1]
    if not username or not password:
        return None

    totp_secret = parts[2] if len(parts) >= 3 and parts[2] else None
    return username, password, totp_secret
