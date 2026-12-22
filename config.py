from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def _parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            ids.add(int(cleaned))
    return frozenset(ids)


@dataclass(frozen=True)
class Settings:
    bot_token: str
    admin_ids: frozenset[int]
    database_path: str
    default_card_number: str
    default_card_holder: str
    default_support_username: str
    default_min_topup: int

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_ids


def load_settings(*, require_token: bool = True) -> Settings:
    token = os.getenv("BOT_TOKEN", "").strip()
    if require_token and not token:
        raise ValueError(
            "BOT_TOKEN در فایل .env تنظیم نشده است. لطفاً فایل .env را از روی .env.example بسازید."
        )

    admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    database_path = os.getenv("DATABASE_PATH", "data/bot.db").strip() or "data/bot.db"

    min_topup_raw = os.getenv("DEFAULT_MIN_TOPUP", "50000").strip()
    try:
        default_min_topup = max(0, int(min_topup_raw))
    except ValueError:
        default_min_topup = 50000

    return Settings(
        bot_token=token,
        admin_ids=admin_ids,
        database_path=database_path,
        default_card_number=os.getenv("DEFAULT_CARD_NUMBER", "تنظیم نشده").strip(),
        default_card_holder=os.getenv("DEFAULT_CARD_HOLDER", "تنظیم نشده").strip(),
        default_support_username=os.getenv("DEFAULT_SUPPORT_USERNAME", "@support").strip(),
        default_min_topup=default_min_topup,
    )
