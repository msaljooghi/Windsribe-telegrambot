from __future__ import annotations

import html
import math
import re
from datetime import datetime, timedelta, timezone

_DIGIT_MAP = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)

# Iran Standard Time (UTC+03:30, no DST since 2022)
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

_DATE_RE = re.compile(
    r"^(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$"
)
_REL_DAYS_RE = re.compile(r"^(\d+)\s*(?:d|day|days|روز)?$", re.IGNORECASE)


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


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> tuple[int, int, int]:
    """Convert Solar Hijri (Jalali) date to Gregorian (standard Borkowski algorithm)."""
    jy += 1595
    days = (
        -355668
        + (365 * jy)
        + ((jy // 33) * 8)
        + (((jy % 33) + 3) // 4)
        + jd
        + ((jm - 1) * 31 if jm < 7 else ((jm - 7) * 30) + 186)
    )
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    sal_a = [
        0,
        31,
        29 if (gy % 4 == 0 and gy % 100 != 0) or (gy % 400 == 0) else 28,
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
        31,
    ]
    gm = 0
    while gm < 13 and gd > sal_a[gm]:
        gd -= sal_a[gm]
        gm += 1
    return gy, gm, gd


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert Gregorian date to Solar Hijri (Jalali)."""
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def parse_expiry_input(raw: str, *, now_dt: datetime | None = None) -> str | None:
    """Parse expiration input into a UTC ISO-8601 timestamp string.

    Supported formats (Persian/Arabic digits supported):
      - Relative days: '20', '20d', '20 روز' (1..3650)
      - Jalali date/datetime: '1405/11/05', '1405-11-05 18:30'
      - Gregorian date/datetime: '2027-01-25', '2027/01/25 18:30'
    Date-only inputs resolve to 23:59:59 Asia/Tehran (UTC+03:30).
    """
    text = normalize_digits(raw or "").strip()
    if not text:
        return None

    now_utc = now_dt.astimezone(timezone.utc) if now_dt else datetime.now(timezone.utc)

    rel_match = _REL_DAYS_RE.match(text)
    if rel_match:
        days = int(rel_match.group(1))
        if days < 1 or days > 3650:
            return None
        return (now_utc + timedelta(days=days)).isoformat(timespec="seconds")

    date_match = _DATE_RE.match(text)
    if not date_match:
        return None

    year = int(date_match.group(1))
    month = int(date_match.group(2))
    day = int(date_match.group(3))
    hour = int(date_match.group(4)) if date_match.group(4) is not None else 23
    minute = int(date_match.group(5)) if date_match.group(5) is not None else 59
    second = int(date_match.group(6)) if date_match.group(6) is not None else 59

    if month < 1 or month > 12 or day < 1 or day > 31:
        return None
    if hour > 23 or minute > 59 or second > 59:
        return None

    if 1300 <= year <= 1500:
        gy, gm, gd = jalali_to_gregorian(year, month, day)
        # Validate round-trip (catches e.g. Esfand 30 on non-leap years or 31 in 30-day months)
        if gregorian_to_jalali(gy, gm, gd) != (year, month, day):
            return None
    elif 1970 <= year <= 2200:
        gy, gm, gd = year, month, day
    else:
        return None

    try:
        local_dt = datetime(gy, gm, gd, hour, minute, second, tzinfo=TEHRAN_TZ)
    except ValueError:
        return None

    return local_dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def get_remaining_days(
    expires_at: str | None, *, now_dt: datetime | None = None
) -> int | None:
    """Return remaining whole days (ceil) until expires_at, 0 if expired, or None if unset."""
    if not expires_at or not str(expires_at).strip():
        return None
    try:
        exp_dt = datetime.fromisoformat(str(expires_at).strip())
    except ValueError:
        return None
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
    now_utc = now_dt.astimezone(timezone.utc) if now_dt else datetime.now(timezone.utc)
    remaining_seconds = (exp_dt - now_utc).total_seconds()
    if remaining_seconds <= 0:
        return 0
    return max(1, math.ceil(remaining_seconds / 86400.0))


def compute_prorated_price(
    full_price: int,
    duration_days: int,
    expires_at: str | None,
    *,
    now_dt: datetime | None = None,
) -> tuple[int, int | None]:
    """Calculate live prorated price rounded down to nearest 1,000 Toman.

    Returns (price_toman, remaining_days). When expires_at is unset, returns (full_price, None).
    When the account covers at least duration_days, returns (full_price, remaining_days).
    When expired, returns (0, 0).
    """
    base_price = max(0, int(full_price))
    remaining_days = get_remaining_days(expires_at, now_dt=now_dt)
    if remaining_days is None:
        return base_price, None
    if remaining_days <= 0:
        return 0, 0

    duration = max(1, int(duration_days))
    if remaining_days >= duration:
        return base_price, remaining_days

    raw_price = (base_price * remaining_days) // duration
    rounded_price = (raw_price // 1000) * 1000
    return max(0, rounded_price), remaining_days


def format_expiry_summary(
    expires_at: str | None, *, now_dt: datetime | None = None
) -> str:
    if not expires_at or not str(expires_at).strip():
        return "بدون تاریخ انقضا (قیمت کامل)"
    try:
        exp_dt = datetime.fromisoformat(str(expires_at).strip())
    except ValueError:
        return str(expires_at)
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
    local_dt = exp_dt.astimezone(TEHRAN_TZ)
    jy, jm, jd = gregorian_to_jalali(local_dt.year, local_dt.month, local_dt.day)
    date_label = f"{jy:04d}/{jm:02d}/{jd:02d} — {local_dt.strftime('%Y-%m-%d %H:%M')}"
    rem = get_remaining_days(expires_at, now_dt=now_dt)
    if rem is None or rem <= 0:
        return f"منقضی شده ⛔ ({date_label})"
    return f"{rem} روز باقی‌مانده (تا {date_label})"


def format_expiry_short(
    expires_at: str | None, *, now_dt: datetime | None = None
) -> str:
    rem = get_remaining_days(expires_at, now_dt=now_dt)
    if rem is None:
        return ""
    if rem <= 0:
        return " ⛔منقضی"
    return f" ⏳{rem}ر"


def parse_account_line(line: str) -> tuple[str, str, str | None, str | None] | None:
    """Parse a bulk-import account line.

    Supported formats:
      username|password
      username|password|totp_secret
      username|password|totp_secret|expires_at
      username|password||expires_at
      username:password (fallback when '|' is not present)
      username:password:totp_secret
      username:password:totp_secret:expires_at
    """
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None

    delimiter = "|" if "|" in raw else ":"
    parts = [p.strip() for p in raw.split(delimiter, 3)]
    if len(parts) < 2:
        return None

    username = parts[0]
    password = parts[1]
    if not username or not password:
        return None

    totp_secret = parts[2] if len(parts) >= 3 and parts[2] else None
    expires_raw = parts[3] if len(parts) >= 4 and parts[3] else None
    return username, password, totp_secret, expires_raw
