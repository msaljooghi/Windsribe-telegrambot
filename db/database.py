from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite

from utils import compute_prorated_price


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_after_iso(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    )


class PurchaseError(Exception):
    """Domain error raised when a purchase cannot be completed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class TwoFARequestError(Exception):
    """Domain error raised when a 2FA code request cannot be processed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PurchaseResult:
    order_id: int
    plan_name: str
    price_paid: int
    new_balance: int
    username: str
    password: str
    has_totp: bool
    max_2fa_requests: int
    created_at: str
    remaining_days: int | None = None
    full_price: int | None = None
    duration_days: int | None = None


DEFAULT_WELCOME_MESSAGE = (
    "👋 به فروشگاه اکانت ویندسکرایب خوش آمدید!\n\n"
    "از منوی زیر می‌توانید:\n"
    "• کیف پول خود را شارژ کنید\n"
    "• اکانت مورد نظر خود را آنی تحویل بگیرید\n"
    "• کد ورود دو مرحله‌ای (2FA) سفارش‌هایتان را دریافت کنید"
)

DEFAULT_RULES_MESSAGE = (
    "📌 قوانین و نکات مهم:\n"
    "۱. پس از خرید، نام کاربری و رمز عبور بلافاصله ارسال می‌شود.\n"
    "۲. هنگام درخواست کد 2FA توسط ویندسکرایب، دکمه «دریافت کد 2FA» را بزنید.\n"
    "۳. در صورت تک‌کاربره یا اشتراکی بودن اکانت، تعداد مجاز درخواست 2FA در مشخصات پلن درج شده است.\n"
    "۴. از تغییر رمز عبور یا تنظیمات امنیتی اکانت‌های اشتراکی خودداری کنید.\n"
    "۵. در صورت بروز مشکل با پشتیبانی در ارتباط باشید."
)

DEFAULT_PAYMENT_INFO_TEMPLATE = (
    "لطفا مبلغ {amount_toman} تومان ({amount_rial} ریال) به کارت زیر واریز نمایید. 👇\n\n"
    "====================\n"
    "{card_number}\n"
    "{card_holder}\n"
    "====================\n\n"
    "🌅 عکس رسید خود را در مرحله بعد ارسال نمایید.\n\n"
    "⚠️ امکان برداشت وجه از کیف پول نیست.\n"
    "⚠️ مسئولیت واریز اشتباهی با شماست."
)

DEFAULT_PLAN_DETAIL_TEMPLATE = (
    "📦 {title}{description_block}\n\n"
    "💵 قیمت: {price}{expiry_note}\n"
    "📅 مدت اعتبار: {duration_days} روز\n"
    "🔐 سقف دریافت کد 2FA: {twofa_limit}\n"
    "📊 وضعیت موجودی: {stock_status}\n"
    "💰 موجودی کیف پول شما: {balance}\n\n"
    "{afford_note}"
)

DEFAULT_SETTINGS_MAP: dict[str, str] = {
    "card_number": "تنظیم نشده",
    "card_holder": "تنظیم نشده",
    "support_username": "@support",
    "min_topup": "50000",
    "welcome_message": DEFAULT_WELCOME_MESSAGE,
    "rules_message": DEFAULT_RULES_MESSAGE,
    "payment_info_template": DEFAULT_PAYMENT_INFO_TEMPLATE,
    "plan_detail_template": DEFAULT_PLAN_DETAIL_TEMPLATE,
}


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    full_name   TEXT NOT NULL,
    balance     INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    is_blocked  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS categories (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    button_style  TEXT NOT NULL DEFAULT '',
    sort_order    INTEGER NOT NULL DEFAULT 0,
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id       INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    name              TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    price             INTEGER NOT NULL CHECK (price >= 0),
    duration_days     INTEGER NOT NULL DEFAULT 30,
    max_2fa_requests  INTEGER NOT NULL DEFAULT 0 CHECK (max_2fa_requests >= 0),
    button_style      TEXT NOT NULL DEFAULT '',
    sort_order        INTEGER NOT NULL DEFAULT 0,
    is_active         INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL,
    password      TEXT NOT NULL,
    totp_secret   TEXT,
    expires_at    TEXT,
    used_count    INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
    notes         TEXT NOT NULL DEFAULT '',
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_accounts_active
    ON accounts(is_active, used_count, id);

CREATE TABLE IF NOT EXISTS orders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id            INTEGER NOT NULL REFERENCES users(user_id),
    plan_id            INTEGER NOT NULL REFERENCES plans(id),
    account_id         INTEGER NOT NULL REFERENCES accounts(id),
    plan_name          TEXT NOT NULL,
    price_paid         INTEGER NOT NULL,
    max_2fa_requests   INTEGER NOT NULL DEFAULT 0,
    used_2fa_requests  INTEGER NOT NULL DEFAULT 0,
    purchase_token     TEXT,
    status             TEXT NOT NULL DEFAULT 'delivered',
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS purchase_tokens (
    token         TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(user_id),
    plan_id       INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    quoted_price  INTEGER,
    used_at       TEXT,
    order_id      INTEGER REFERENCES orders(id) ON DELETE SET NULL,
    expires_at    TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_purchase_tokens_user
    ON purchase_tokens(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS topups (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER NOT NULL REFERENCES users(user_id),
    amount            INTEGER NOT NULL CHECK (amount > 0),
    receipt_file_id   TEXT NOT NULL,
    receipt_type      TEXT NOT NULL DEFAULT 'photo',
    user_note         TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'pending',
    reviewed_by       INTEGER,
    reject_reason     TEXT,
    created_at        TEXT NOT NULL,
    reviewed_at       TEXT
);

CREATE INDEX IF NOT EXISTS idx_topups_status ON topups(status, created_at ASC);

CREATE TABLE IF NOT EXISTS twofa_requests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    user_id      INTEGER NOT NULL REFERENCES users(user_id),
    account_id   INTEGER NOT NULL REFERENCES accounts(id),
    mode         TEXT NOT NULL,
    code         TEXT,
    status       TEXT NOT NULL DEFAULT 'pending',
    handled_by   INTEGER,
    created_at   TEXT NOT NULL,
    handled_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_twofa_status ON twofa_requests(status, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_twofa_order ON twofa_requests(order_id, status);

CREATE TABLE IF NOT EXISTS wallet_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(user_id),
    delta       INTEGER NOT NULL,
    reason      TEXT NOT NULL,
    actor_id    INTEGER,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fsm_states (
    storage_key TEXT PRIMARY KEY,
    state       TEXT,
    data        TEXT NOT NULL DEFAULT '{}',
    updated_at  TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        self._tx_lock = asyncio.Lock()

    async def connect(self, default_settings: dict[str, str] | None = None) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._conn.execute("PRAGMA foreign_keys = ON;")
        await self._conn.execute("PRAGMA busy_timeout = 5000;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._migrate_accounts_table()
        await self._migrate_categories_and_plans()
        await self._migrate_orders_purchase_token()
        await self._migrate_expiry_and_quoted_price()

        defaults = dict(DEFAULT_SETTINGS_MAP)
        if default_settings:
            defaults.update(default_settings)

        for key, value in defaults.items():
            await self._conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (key, str(value)),
            )

    async def _migrate_accounts_table(self) -> None:
        """Migrate legacy per-plan/limited accounts table to global unlimited pool."""
        async with self.conn.execute("PRAGMA table_info(accounts)") as cur:
            cols = {str(row["name"]) for row in await cur.fetchall()}

        if "plan_id" not in cols and "max_uses" not in cols:
            return

        async with self._tx_lock:
            await self.conn.execute("PRAGMA foreign_keys = OFF;")
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
                await self.conn.execute(
                    """
                    CREATE TABLE accounts_new (
                        id            INTEGER PRIMARY KEY AUTOINCREMENT,
                        username      TEXT NOT NULL,
                        password      TEXT NOT NULL,
                        totp_secret   TEXT,
                        used_count    INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
                        notes         TEXT NOT NULL DEFAULT '',
                        is_active     INTEGER NOT NULL DEFAULT 1,
                        created_at    TEXT NOT NULL
                    )
                    """
                )
                await self.conn.execute(
                    """
                    INSERT INTO accounts_new(
                        id, username, password, totp_secret, used_count, notes, is_active, created_at
                    )
                    SELECT id, username, password, totp_secret, used_count, notes, is_active, created_at
                    FROM accounts
                    """
                )
                await self.conn.execute("DROP TABLE accounts")
                await self.conn.execute("ALTER TABLE accounts_new RENAME TO accounts")
                await self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_accounts_active ON accounts(is_active, used_count, id)"
                )
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise
            finally:
                await self.conn.execute("PRAGMA foreign_keys = ON;")

    async def _migrate_categories_and_plans(self) -> None:
        """Add category/style/sort columns to legacy plans table and group orphan plans."""
        async with self.conn.execute("PRAGMA table_info(plans)") as cur:
            cols = {str(row["name"]) for row in await cur.fetchall()}

        altered = False
        if "category_id" not in cols:
            await self.conn.execute(
                "ALTER TABLE plans ADD COLUMN category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL"
            )
            altered = True
        if "button_style" not in cols:
            await self.conn.execute(
                "ALTER TABLE plans ADD COLUMN button_style TEXT NOT NULL DEFAULT ''"
            )
            altered = True
        if "sort_order" not in cols:
            await self.conn.execute(
                "ALTER TABLE plans ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0"
            )
            altered = True

        # Only auto-group orphan plans if there are plans with NULL category_id
        async with self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM plans WHERE category_id IS NULL"
        ) as cur:
            orphan_count = int((await cur.fetchone())["cnt"])

        if orphan_count > 0:
            async with self.conn.execute(
                "SELECT id FROM categories ORDER BY sort_order ASC, id ASC LIMIT 1"
            ) as cur:
                cat_row = await cur.fetchone()
            if cat_row:
                default_cat_id = int(cat_row["id"])
            else:
                cur = await self.conn.execute(
                    """
                    INSERT INTO categories(name, description, button_style, sort_order, is_active, created_at)
                    VALUES (?, '', 'danger', 1, 1, ?)
                    """,
                    ("ویندسکرایب پرو", utc_now_iso()),
                )
                default_cat_id = int(cur.lastrowid)

            await self.conn.execute(
                "UPDATE plans SET category_id = ? WHERE category_id IS NULL",
                (default_cat_id,),
            )

        if altered:
            await self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_plans_category ON plans(category_id, is_active, sort_order, price)"
            )

    async def _migrate_orders_purchase_token(self) -> None:
        """Ensure orders.purchase_token column and its unique index exist."""
        async with self.conn.execute("PRAGMA table_info(orders)") as cur:
            cols = {str(row["name"]) for row in await cur.fetchall()}

        if "purchase_token" not in cols:
            await self.conn.execute(
                "ALTER TABLE orders ADD COLUMN purchase_token TEXT"
            )

        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_purchase_token "
            "ON orders(purchase_token)"
        )

    async def _migrate_expiry_and_quoted_price(self) -> None:
        """Add accounts.expires_at and purchase_tokens.quoted_price columns if missing."""
        async with self.conn.execute("PRAGMA table_info(accounts)") as cur:
            acc_cols = {str(row["name"]) for row in await cur.fetchall()}
        if "expires_at" not in acc_cols:
            await self.conn.execute("ALTER TABLE accounts ADD COLUMN expires_at TEXT")

        async with self.conn.execute("PRAGMA table_info(purchase_tokens)") as cur:
            tok_cols = {str(row["name"]) for row in await cur.fetchall()}
        if "quoted_price" not in tok_cols:
            await self.conn.execute(
                "ALTER TABLE purchase_tokens ADD COLUMN quoted_price INTEGER"
            )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    # ---------- Settings ----------

    async def get_setting(self, key: str, default: str = "") -> str:
        async with self._tx_lock:
            async with self.conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ) as cur:
                row = await cur.fetchone()
                return str(row["value"]) if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with self._tx_lock:
            await self.conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    async def get_all_settings(self) -> dict[str, str]:
        async with self._tx_lock:
            async with self.conn.execute("SELECT key, value FROM settings") as cur:
                rows = await cur.fetchall()
                return {str(r["key"]): str(r["value"]) for r in rows}

    # ---------- Users ----------

    async def upsert_user(
        self, user_id: int, username: str | None, full_name: str
    ) -> dict[str, Any]:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute(
                """
                INSERT INTO users(user_id, username, full_name, balance, is_blocked, created_at, updated_at)
                VALUES (?, ?, ?, 0, 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    updated_at = excluded.updated_at
                """,
                (user_id, username, full_name, now, now),
            )
            async with self.conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            return dict(row)

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        async with self._tx_lock:
            async with self.conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def find_user(self, query: str) -> dict[str, Any] | None:
        cleaned = query.strip().lstrip("@")
        if cleaned.isdigit():
            return await self.get_user(int(cleaned))
        async with self._tx_lock:
            async with self.conn.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?) LIMIT 1",
                (cleaned,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def get_all_user_ids(self) -> list[int]:
        async with self._tx_lock:
            async with self.conn.execute(
                "SELECT user_id FROM users WHERE is_blocked = 0"
            ) as cur:
                rows = await cur.fetchall()
                return [int(r["user_id"]) for r in rows]

    async def adjust_balance(
        self, user_id: int, delta: int, reason: str, actor_id: int | None = None
    ) -> int:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT balance FROM users WHERE user_id = ?", (user_id,)
                ) as cur:
                    row = await cur.fetchone()
                if not row:
                    await self.conn.execute("ROLLBACK")
                    raise ValueError("کاربر یافت نشد.")

                new_balance = int(row["balance"]) + delta
                if new_balance < 0:
                    await self.conn.execute("ROLLBACK")
                    raise ValueError("موجودی کاربر نمی‌تواند منفی شود.")

                await self.conn.execute(
                    "UPDATE users SET balance = ?, updated_at = ? WHERE user_id = ?",
                    (new_balance, now, user_id),
                )
                await self.conn.execute(
                    "INSERT INTO wallet_logs(user_id, delta, reason, actor_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, delta, reason, actor_id, now),
                )
                await self.conn.execute("COMMIT")
                return new_balance
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    async def set_user_blocked(self, user_id: int, blocked: bool) -> bool:
        async with self._tx_lock:
            cur = await self.conn.execute(
                "UPDATE users SET is_blocked = ?, updated_at = ? WHERE user_id = ?",
                (1 if blocked else 0, utc_now_iso(), user_id),
            )
            return cur.rowcount > 0

    # ---------- Categories (Product Types) ----------

    async def create_category(
        self,
        name: str,
        description: str = "",
        button_style: str = "",
        sort_order: int = 0,
    ) -> int:
        async with self._tx_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO categories(name, description, button_style, sort_order, is_active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (name.strip(), description.strip(), button_style.strip(), int(sort_order), utc_now_iso()),
            )
            return int(cur.lastrowid)

    async def get_category(self, category_id: int) -> dict[str, Any] | None:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT c.*,
                       COUNT(DISTINCT p.id) AS plans_count,
                       COUNT(DISTINCT CASE WHEN p.is_active = 1 THEN p.id END) AS active_plans_count
                FROM categories c
                LEFT JOIN plans p ON p.category_id = c.id
                WHERE c.id = ?
                GROUP BY c.id
                """,
                (category_id,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_categories(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        where = "WHERE c.is_active = 1" if active_only else ""
        async with self._tx_lock:
            async with self.conn.execute(
                f"""
                SELECT c.*,
                       COUNT(DISTINCT p.id) AS plans_count,
                       COUNT(DISTINCT CASE WHEN p.is_active = 1 THEN p.id END) AS active_plans_count
                FROM categories c
                LEFT JOIN plans p ON p.category_id = c.id
                {where}
                GROUP BY c.id
                ORDER BY c.sort_order ASC, c.id ASC
                """
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def update_category_field(self, category_id: int, field: str, value: Any) -> bool:
        allowed = {"name", "description", "button_style", "sort_order", "is_active"}
        if field not in allowed:
            raise ValueError(f"Unsupported category field: {field}")
        async with self._tx_lock:
            cur = await self.conn.execute(
                f"UPDATE categories SET {field} = ? WHERE id = ?", (value, category_id)
            )
            return cur.rowcount > 0

    async def delete_category(self, category_id: int) -> tuple[bool, str]:
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT COUNT(*) AS cnt FROM plans WHERE category_id = ?", (category_id,)
                ) as cur:
                    plans_cnt = int((await cur.fetchone())["cnt"])
                if plans_cnt > 0:
                    await self.conn.execute("ROLLBACK")
                    return (
                        False,
                        "این نوع محصول دارای پلن/قیمت زیرمجموعه است. ابتدا آن‌ها را حذف یا به دسته دیگری منتقل کنید، یا این دسته را غیرفعال نمایید.",
                    )

                cur = await self.conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
                await self.conn.execute("COMMIT")
                return (cur.rowcount > 0, "نوع محصول حذف شد." if cur.rowcount > 0 else "نوع محصول یافت نشد.")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    # ---------- Plans (Variants inside a Category) ----------

    async def create_plan(
        self,
        name: str,
        price: int,
        duration_days: int = 30,
        max_2fa_requests: int = 0,
        description: str = "",
        category_id: int | None = None,
        button_style: str = "",
        sort_order: int = 0,
    ) -> int:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                target_cat_id = category_id
                if target_cat_id is None:
                    async with self.conn.execute(
                        "SELECT id FROM categories ORDER BY sort_order ASC, id ASC LIMIT 1"
                    ) as cur:
                        cat = await cur.fetchone()
                    if cat:
                        target_cat_id = int(cat["id"])
                    else:
                        cat_cur = await self.conn.execute(
                            """
                            INSERT INTO categories(name, description, button_style, sort_order, is_active, created_at)
                            VALUES (?, '', 'danger', 0, 1, ?)
                            """,
                            ("ویندسکرایب پرو", now),
                        )
                        target_cat_id = int(cat_cur.lastrowid)

                cur = await self.conn.execute(
                    """
                    INSERT INTO plans(
                        category_id, name, description, price, duration_days,
                        max_2fa_requests, button_style, sort_order, is_active, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        target_cat_id,
                        name.strip(),
                        description.strip(),
                        price,
                        duration_days,
                        max_2fa_requests,
                        button_style.strip(),
                        int(sort_order),
                        now,
                    ),
                )
                plan_id = int(cur.lastrowid)
                await self.conn.execute("COMMIT")
                return plan_id
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    async def get_plan(self, plan_id: int) -> dict[str, Any] | None:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT p.*,
                       c.name AS category_name,
                       c.is_active AS category_is_active,
                       COUNT(o.id) AS sold_count
                FROM plans p
                LEFT JOIN categories c ON c.id = p.category_id
                LEFT JOIN orders o ON o.plan_id = p.id
                WHERE p.id = ?
                GROUP BY p.id
                """,
                (plan_id,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_plans(
        self, *, active_only: bool = False, category_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("p.is_active = 1")
        if category_id is not None:
            clauses.append("p.category_id = ?")
            params.append(category_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._tx_lock:
            async with self.conn.execute(
                f"""
                SELECT p.*,
                       c.name AS category_name,
                       COUNT(o.id) AS sold_count
                FROM plans p
                LEFT JOIN categories c ON c.id = p.category_id
                LEFT JOIN orders o ON o.plan_id = p.id
                {where}
                GROUP BY p.id
                ORDER BY p.sort_order ASC, p.price ASC, p.id ASC
                """,
                params,
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def update_plan_field(self, plan_id: int, field: str, value: Any) -> bool:
        allowed = {
            "category_id",
            "name",
            "description",
            "price",
            "duration_days",
            "max_2fa_requests",
            "button_style",
            "sort_order",
            "is_active",
        }
        if field not in allowed:
            raise ValueError(f"Unsupported field: {field}")
        async with self._tx_lock:
            cur = await self.conn.execute(
                f"UPDATE plans SET {field} = ? WHERE id = ?", (value, plan_id)
            )
            return cur.rowcount > 0

    async def delete_plan(self, plan_id: int) -> tuple[bool, str]:
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT COUNT(*) AS cnt FROM orders WHERE plan_id = ?", (plan_id,)
                ) as cur:
                    orders_cnt = int((await cur.fetchone())["cnt"])
                if orders_cnt > 0:
                    await self.conn.execute("ROLLBACK")
                    return False, "این پلن دارای سفارش ثبت‌شده است و قابل حذف نیست؛ می‌توانید آن را غیرفعال کنید."

                cur = await self.conn.execute("DELETE FROM plans WHERE id = ?", (plan_id,))
                await self.conn.execute("COMMIT")
                return (cur.rowcount > 0, "پلن حذف شد." if cur.rowcount > 0 else "پلن یافت نشد.")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    # ---------- Accounts (Global Unlimited Pool) ----------

    async def count_active_accounts(self) -> int:
        now = utc_now_iso()
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM accounts
                WHERE is_active = 1 AND (expires_at IS NULL OR expires_at > ?)
                """,
                (now,),
            ) as cur:
                return int((await cur.fetchone())["cnt"])

    async def get_next_available_account(self) -> dict[str, Any] | None:
        now = utc_now_iso()
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT * FROM accounts
                WHERE is_active = 1 AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY used_count ASC, id ASC
                LIMIT 1
                """,
                (now,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def add_account(
        self,
        username: str,
        password: str,
        totp_secret: str | None = None,
        notes: str = "",
        expires_at: str | None = None,
    ) -> int:
        async with self._tx_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO accounts(username, password, totp_secret, expires_at, used_count, notes, is_active, created_at)
                VALUES (?, ?, ?, ?, 0, ?, 1, ?)
                """,
                (
                    username.strip(),
                    password.strip(),
                    totp_secret.strip() if totp_secret else None,
                    expires_at.strip() if expires_at else None,
                    notes.strip(),
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid)

    async def list_accounts(self, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT *
                FROM accounts
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def get_account(self, account_id: int) -> dict[str, Any] | None:
        async with self._tx_lock:
            async with self.conn.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (account_id,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def toggle_account(self, account_id: int) -> bool | None:
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT is_active FROM accounts WHERE id = ?", (account_id,)
                ) as cur:
                    row = await cur.fetchone()
                if not row:
                    await self.conn.execute("ROLLBACK")
                    return None
                new_state = 0 if row["is_active"] else 1
                await self.conn.execute(
                    "UPDATE accounts SET is_active = ? WHERE id = ?", (new_state, account_id)
                )
                await self.conn.execute("COMMIT")
                return bool(new_state)
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    async def update_account_totp(self, account_id: int, totp_secret: str | None) -> bool:
        async with self._tx_lock:
            cur = await self.conn.execute(
                "UPDATE accounts SET totp_secret = ? WHERE id = ?",
                (totp_secret.strip() if totp_secret else None, account_id),
            )
            return cur.rowcount > 0

    async def update_account_expiry(
        self, account_id: int, expires_at: str | None
    ) -> bool:
        async with self._tx_lock:
            cur = await self.conn.execute(
                "UPDATE accounts SET expires_at = ? WHERE id = ?",
                (expires_at.strip() if expires_at else None, account_id),
            )
            return cur.rowcount > 0

    async def delete_account(self, account_id: int) -> tuple[bool, str]:
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT COUNT(*) AS cnt FROM orders WHERE account_id = ?", (account_id,)
                ) as cur:
                    orders_cnt = int((await cur.fetchone())["cnt"])
                if orders_cnt > 0:
                    await self.conn.execute("ROLLBACK")
                    return False, "این اکانت قبلاً فروخته شده و قابل حذف نیست؛ می‌توانید آن را غیرفعال کنید."

                cur = await self.conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
                await self.conn.execute("COMMIT")
                return (cur.rowcount > 0, "اکانت حذف شد." if cur.rowcount > 0 else "اکانت یافت نشد.")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    # ---------- Orders & Purchases ----------

    async def create_purchase_token(
        self,
        user_id: int,
        plan_id: int,
        ttl_seconds: int = 900,
        *,
        quoted_price: int | None = None,
    ) -> str:
        """Issue a one-time cryptographic token bound to a user, plan, and optional quoted price."""
        now = utc_now_iso()
        expires_at = utc_after_iso(ttl_seconds)
        prune_before = utc_after_iso(-86400)
        token = secrets.token_hex(16)
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                await self.conn.execute(
                    "DELETE FROM purchase_tokens WHERE created_at < ?",
                    (prune_before,),
                )
                await self.conn.execute(
                    """
                    INSERT INTO purchase_tokens(
                        token, user_id, plan_id, quoted_price, used_at, order_id, expires_at, created_at
                    )
                    VALUES (?, ?, ?, ?, NULL, NULL, ?, ?)
                    """,
                    (token, user_id, plan_id, quoted_price, expires_at, now),
                )
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise
        return token

    async def purchase_plan(
        self,
        user_id: int,
        purchase_token: str,
        *,
        plan_id: int | None = None,
    ) -> PurchaseResult:
        token = (purchase_token or "").strip() if isinstance(purchase_token, str) else ""
        if not token:
            raise PurchaseError(
                "invalid_token",
                "شناسه تایید خرید نامعتبر است. لطفاً دوباره محصول را انتخاب کنید.",
            )

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    """
                    SELECT token, user_id, plan_id, quoted_price, used_at, expires_at
                    FROM purchase_tokens WHERE token = ?
                    """,
                    (token,),
                ) as cur:
                    token_row = await cur.fetchone()
                if not token_row:
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError(
                        "invalid_token",
                        "این تایید خرید نامعتبر یا منقضی شده است. لطفاً دوباره محصول را از منوی خرید انتخاب کنید.",
                    )

                token_plan_id = int(token_row["plan_id"])
                if int(token_row["user_id"]) != user_id or (
                    plan_id is not None and token_plan_id != plan_id
                ):
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError(
                        "invalid_token",
                        "این تایید خرید متعلق به شما یا این محصول نیست.",
                    )
                if token_row["used_at"] is not None:
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError(
                        "duplicate_purchase",
                        "این سفارش قبلاً ثبت شده است. لطفاً بخش «📦 سفارش‌های من» را بررسی کنید.",
                    )
                if str(token_row["expires_at"]) < now:
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError(
                        "token_expired",
                        "مهلت تایید این خرید به پایان رسیده است. لطفاً دوباره محصول را انتخاب کنید.",
                    )

                claim_cur = await self.conn.execute(
                    """
                    UPDATE purchase_tokens
                    SET used_at = ?
                    WHERE token = ? AND user_id = ? AND plan_id = ? AND used_at IS NULL
                    """,
                    (now, token, user_id, token_plan_id),
                )
                if claim_cur.rowcount != 1:
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError(
                        "duplicate_purchase",
                        "این سفارش قبلاً ثبت شده است. لطفاً بخش «📦 سفارش‌های من» را بررسی کنید.",
                    )

                async with self.conn.execute(
                    "SELECT is_blocked, balance FROM users WHERE user_id = ?", (user_id,)
                ) as cur:
                    user_row = await cur.fetchone()
                if not user_row:
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError("user_not_found", "حساب کاربری شما یافت نشد. لطفاً /start را بزنید.")
                if user_row["is_blocked"]:
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError("blocked", "دسترسی حساب شما محدود شده است.")

                async with self.conn.execute(
                    """
                    SELECT p.id, p.name, p.price, p.duration_days, p.max_2fa_requests, p.is_active,
                           c.name AS category_name,
                           c.is_active AS category_is_active
                    FROM plans p
                    LEFT JOIN categories c ON c.id = p.category_id
                    WHERE p.id = ?
                    """,
                    (token_plan_id,),
                ) as cur:
                    plan_row = await cur.fetchone()
                if (
                    not plan_row
                    or not plan_row["is_active"]
                    or (plan_row["category_is_active"] is not None and not plan_row["category_is_active"])
                ):
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError("plan_unavailable", "این پلن در حال حاضر فعال نیست.")

                async with self.conn.execute(
                    """
                    SELECT id, username, password, totp_secret, expires_at
                    FROM accounts
                    WHERE is_active = 1 AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY used_count ASC, id ASC
                    LIMIT 1
                    """,
                    (now,),
                ) as cur:
                    acc_row = await cur.fetchone()
                if not acc_row:
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError(
                        "out_of_stock",
                        "متأسفانه در حال حاضر هیچ اکانت فعالی در انبار وجود ندارد.",
                    )

                display_name = (
                    f"{plan_row['category_name']} — {plan_row['name']}"
                    if plan_row["category_name"]
                    else str(plan_row["name"])
                )

                full_price = int(plan_row["price"])
                price, remaining_days = compute_prorated_price(
                    full_price,
                    int(plan_row["duration_days"]),
                    acc_row["expires_at"],
                    now_dt=now_dt,
                )
                quoted_price = token_row["quoted_price"]
                if quoted_price is not None and price != int(quoted_price):
                    await self.conn.execute("ROLLBACK")
                    raise PurchaseError(
                        "price_changed",
                        f"قیمت لحظه‌ای به‌روزرسانی شده است (قیمت جدید: {price:,} تومان). "
                        "لطفاً دوباره محصول را باز کرده و تایید کنید.",
                    )

                balance = int(user_row["balance"])
                if balance < price:
                    await self.conn.execute("ROLLBACK")
                    shortfall = price - balance
                    raise PurchaseError(
                        "insufficient_balance",
                        f"موجودی کیف پول شما کافی نیست. مبلغ کسری: {shortfall:,} تومان",
                    )

                new_balance = balance - price
                await self.conn.execute(
                    "UPDATE users SET balance = ?, updated_at = ? WHERE user_id = ?",
                    (new_balance, now, user_id),
                )
                await self.conn.execute(
                    "UPDATE accounts SET used_count = used_count + 1 WHERE id = ?",
                    (int(acc_row["id"]),),
                )
                order_cur = await self.conn.execute(
                    """
                    INSERT INTO orders(
                        user_id, plan_id, account_id, plan_name, price_paid,
                        max_2fa_requests, used_2fa_requests, purchase_token, status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, 'delivered', ?)
                    """,
                    (
                        user_id,
                        token_plan_id,
                        int(acc_row["id"]),
                        str(display_name),
                        price,
                        int(plan_row["max_2fa_requests"]),
                        token,
                        now,
                    ),
                )
                order_id = int(order_cur.lastrowid)
                await self.conn.execute(
                    "UPDATE purchase_tokens SET order_id = ? WHERE token = ?",
                    (order_id, token),
                )
                await self.conn.execute(
                    "INSERT INTO wallet_logs(user_id, delta, reason, actor_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, -price, f"خرید سفارش #{order_id} ({display_name})", user_id, now),
                )
                await self.conn.execute("COMMIT")

                return PurchaseResult(
                    order_id=order_id,
                    plan_name=str(display_name),
                    price_paid=price,
                    new_balance=new_balance,
                    username=str(acc_row["username"]),
                    password=str(acc_row["password"]),
                    has_totp=bool(acc_row["totp_secret"]),
                    max_2fa_requests=int(plan_row["max_2fa_requests"]),
                    created_at=now,
                    remaining_days=remaining_days,
                    full_price=full_price,
                    duration_days=int(plan_row["duration_days"]),
                )
            except PurchaseError:
                raise
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    async def get_user_orders(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT o.*, a.username, a.password,
                       CASE WHEN a.totp_secret IS NOT NULL AND a.totp_secret != '' THEN 1 ELSE 0 END AS has_totp
                FROM orders o
                JOIN accounts a ON a.id = o.account_id
                WHERE o.user_id = ?
                ORDER BY o.id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def get_order_details(self, order_id: int) -> dict[str, Any] | None:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT o.*, a.username, a.password, a.totp_secret, a.is_active AS account_active,
                       u.full_name AS user_full_name, u.username AS user_username
                FROM orders o
                JOIN accounts a ON a.id = o.account_id
                JOIN users u ON u.user_id = o.user_id
                WHERE o.id = ?
                """,
                (order_id,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    # ---------- 2FA Requests ----------

    async def record_totp_delivery(
        self,
        order_id: int,
        user_id: int,
        code: str,
        *,
        cooldown_seconds: int = 5,
        window_seconds: int = 30,
    ) -> int:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT user_id, account_id, max_2fa_requests, used_2fa_requests FROM orders WHERE id = ?",
                    (order_id,),
                ) as cur:
                    order = await cur.fetchone()
                if not order or int(order["user_id"]) != user_id:
                    await self.conn.execute("ROLLBACK")
                    raise TwoFARequestError("not_found", "سفارش یافت نشد.")

                last_row = None
                elapsed: float | None = None
                if cooldown_seconds > 0 or window_seconds > 0:
                    async with self.conn.execute(
                        """
                        SELECT id, code, created_at FROM twofa_requests
                        WHERE order_id = ? AND mode = 'totp'
                        ORDER BY id DESC
                        LIMIT 1
                        """,
                        (order_id,),
                    ) as cur:
                        last_row = await cur.fetchone()
                    if last_row:
                        try:
                            last_dt = datetime.fromisoformat(str(last_row["created_at"]))
                            if last_dt.tzinfo is None:
                                last_dt = last_dt.replace(tzinfo=timezone.utc)
                            elapsed = (now_dt - last_dt).total_seconds()
                        except ValueError:
                            elapsed = None

                if (
                    cooldown_seconds > 0
                    and last_row is not None
                    and elapsed is not None
                    and elapsed < cooldown_seconds
                ):
                    wait_sec = (
                        cooldown_seconds
                        if elapsed < 0
                        else max(1, int(cooldown_seconds - elapsed))
                    )
                    await self.conn.execute("ROLLBACK")
                    raise TwoFARequestError(
                        "cooldown",
                        f"لطفاً {wait_sec} ثانیه صبر کنید و دوباره امتحان کنید.",
                    )

                # Same TOTP code inside its 30s validity window does not consume quota again
                if (
                    window_seconds > 0
                    and last_row is not None
                    and elapsed is not None
                    and 0 <= elapsed < window_seconds
                    and str(last_row["code"]) == code
                ):
                    await self.conn.execute("COMMIT")
                    return int(last_row["id"])

                max_req = int(order["max_2fa_requests"])
                used_req = int(order["used_2fa_requests"])
                if max_req > 0 and used_req >= max_req:
                    await self.conn.execute("ROLLBACK")
                    raise TwoFARequestError(
                        "limit_reached",
                        f"سقف مجاز دریافت کد 2FA برای این سفارش ({max_req} بار) به پایان رسیده است.",
                    )

                await self.conn.execute(
                    "UPDATE orders SET used_2fa_requests = used_2fa_requests + 1 WHERE id = ?",
                    (order_id,),
                )
                cur = await self.conn.execute(
                    """
                    INSERT INTO twofa_requests(order_id, user_id, account_id, mode, code, status, handled_by, created_at, handled_at)
                    VALUES (?, ?, ?, 'totp', ?, 'answered', NULL, ?, ?)
                    """,
                    (order_id, user_id, int(order["account_id"]), code, now, now),
                )
                req_id = int(cur.lastrowid)
                await self.conn.execute("COMMIT")
                return req_id
            except TwoFARequestError:
                raise
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    async def create_manual_2fa_request(self, order_id: int, user_id: int) -> int:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT user_id, account_id, max_2fa_requests, used_2fa_requests FROM orders WHERE id = ?",
                    (order_id,),
                ) as cur:
                    order = await cur.fetchone()
                if not order or int(order["user_id"]) != user_id:
                    await self.conn.execute("ROLLBACK")
                    raise TwoFARequestError("not_found", "سفارش یافت نشد.")

                max_req = int(order["max_2fa_requests"])
                used_req = int(order["used_2fa_requests"])
                if max_req > 0 and used_req >= max_req:
                    await self.conn.execute("ROLLBACK")
                    raise TwoFARequestError(
                        "limit_reached",
                        f"سقف مجاز دریافت کد 2FA برای این سفارش ({max_req} بار) به پایان رسیده است.",
                    )

                async with self.conn.execute(
                    "SELECT id FROM twofa_requests WHERE order_id = ? AND status = 'pending' LIMIT 1",
                    (order_id,),
                ) as cur:
                    existing = await cur.fetchone()
                if existing:
                    await self.conn.execute("ROLLBACK")
                    raise TwoFARequestError(
                        "already_pending",
                        "درخواست قبلی شما هنوز در انتظار پاسخ ادمین است. لطفاً کمی صبر کنید.",
                    )

                cur = await self.conn.execute(
                    """
                    INSERT INTO twofa_requests(order_id, user_id, account_id, mode, status, created_at)
                    VALUES (?, ?, ?, 'manual', 'pending', ?)
                    """,
                    (order_id, user_id, int(order["account_id"]), now),
                )
                req_id = int(cur.lastrowid)
                await self.conn.execute("COMMIT")
                return req_id
            except TwoFARequestError:
                raise
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    async def get_twofa_request(self, request_id: int) -> dict[str, Any] | None:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT r.*, o.plan_name, o.max_2fa_requests, o.used_2fa_requests,
                       a.username AS account_username,
                       u.full_name AS user_full_name, u.username AS user_username
                FROM twofa_requests r
                JOIN orders o ON o.id = r.order_id
                JOIN accounts a ON a.id = r.account_id
                JOIN users u ON u.user_id = r.user_id
                WHERE r.id = ?
                """,
                (request_id,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_pending_2fa_requests(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT r.*, o.plan_name, a.username AS account_username,
                       u.full_name AS user_full_name, u.username AS user_username
                FROM twofa_requests r
                JOIN orders o ON o.id = r.order_id
                JOIN accounts a ON a.id = r.account_id
                JOIN users u ON u.user_id = r.user_id
                WHERE r.status = 'pending' AND r.mode = 'manual'
                ORDER BY r.created_at ASC
                LIMIT ?
                """,
                (limit,),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def answer_2fa_request(
        self, request_id: int, code: str, admin_id: int
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT * FROM twofa_requests WHERE id = ? AND status = 'pending'",
                    (request_id,),
                ) as cur:
                    req = await cur.fetchone()
                if not req:
                    await self.conn.execute("ROLLBACK")
                    return None

                await self.conn.execute(
                    """
                    UPDATE twofa_requests
                    SET status = 'answered', code = ?, handled_by = ?, handled_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (code.strip(), admin_id, now, request_id),
                )
                await self.conn.execute(
                    "UPDATE orders SET used_2fa_requests = used_2fa_requests + 1 WHERE id = ?",
                    (int(req["order_id"]),),
                )
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise
        return await self.get_twofa_request(request_id)

    async def reject_2fa_request(
        self, request_id: int, admin_id: int
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    """
                    UPDATE twofa_requests
                    SET status = 'rejected', handled_by = ?, handled_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (admin_id, now, request_id),
                )
                if cur.rowcount == 0:
                    await self.conn.execute("ROLLBACK")
                    return None
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise
        return await self.get_twofa_request(request_id)

    # ---------- Top-ups ----------

    async def create_topup(
        self,
        user_id: int,
        amount: int,
        receipt_file_id: str,
        receipt_type: str = "photo",
        user_note: str = "",
    ) -> int:
        async with self._tx_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO topups(user_id, amount, receipt_file_id, receipt_type, user_note, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (user_id, amount, receipt_file_id, receipt_type, user_note.strip(), utc_now_iso()),
            )
            return int(cur.lastrowid)

    async def get_topup(self, topup_id: int) -> dict[str, Any] | None:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT t.*, u.full_name AS user_full_name, u.username AS user_username, u.balance AS user_balance
                FROM topups t
                JOIN users u ON u.user_id = t.user_id
                WHERE t.id = ?
                """,
                (topup_id,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_pending_topups(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self._tx_lock:
            async with self.conn.execute(
                """
                SELECT t.*, u.full_name AS user_full_name, u.username AS user_username
                FROM topups t
                JOIN users u ON u.user_id = t.user_id
                WHERE t.status = 'pending'
                ORDER BY t.created_at ASC
                LIMIT ?
                """,
                (limit,),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def approve_topup(self, topup_id: int, admin_id: int) -> dict[str, Any] | None:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                async with self.conn.execute(
                    "SELECT * FROM topups WHERE id = ? AND status = 'pending'", (topup_id,)
                ) as cur:
                    topup = await cur.fetchone()
                if not topup:
                    await self.conn.execute("ROLLBACK")
                    return None

                cur = await self.conn.execute(
                    """
                    UPDATE topups
                    SET status = 'approved', reviewed_by = ?, reviewed_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (admin_id, now, topup_id),
                )
                if cur.rowcount == 0:
                    await self.conn.execute("ROLLBACK")
                    return None

                user_id = int(topup["user_id"])
                amount = int(topup["amount"])
                await self.conn.execute(
                    "UPDATE users SET balance = balance + ?, updated_at = ? WHERE user_id = ?",
                    (amount, now, user_id),
                )
                await self.conn.execute(
                    "INSERT INTO wallet_logs(user_id, delta, reason, actor_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, amount, f"تایید شارژ کارت‌به‌کارت #{topup_id}", admin_id, now),
                )
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise
        return await self.get_topup(topup_id)

    async def reject_topup(
        self, topup_id: int, admin_id: int, reason: str = ""
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self.conn.execute(
                    """
                    UPDATE topups
                    SET status = 'rejected', reviewed_by = ?, reject_reason = ?, reviewed_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (admin_id, reason.strip(), now, topup_id),
                )
                if cur.rowcount == 0:
                    await self.conn.execute("ROLLBACK")
                    return None
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise
        return await self.get_topup(topup_id)

    # ---------- Statistics ----------

    async def get_stats(self) -> dict[str, Any]:
        now = utc_now_iso()
        stats: dict[str, Any] = {}
        queries: list[tuple[str, str, tuple[Any, ...]]] = [
            ("users_count", "SELECT COUNT(*) AS v FROM users", ()),
            ("total_balance", "SELECT COALESCE(SUM(balance), 0) AS v FROM users", ()),
            ("orders_count", "SELECT COUNT(*) AS v FROM orders", ()),
            ("total_revenue", "SELECT COALESCE(SUM(price_paid), 0) AS v FROM orders", ()),
            ("pending_topups", "SELECT COUNT(*) AS v FROM topups WHERE status = 'pending'", ()),
            (
                "pending_2fa",
                "SELECT COUNT(*) AS v FROM twofa_requests WHERE status = 'pending' AND mode = 'manual'",
                (),
            ),
            (
                "active_accounts",
                "SELECT COUNT(*) AS v FROM accounts WHERE is_active = 1 AND (expires_at IS NULL OR expires_at > ?)",
                (now,),
            ),
            (
                "expired_accounts",
                "SELECT COUNT(*) AS v FROM accounts WHERE is_active = 1 AND expires_at IS NOT NULL AND expires_at <= ?",
                (now,),
            ),
            ("total_accounts", "SELECT COUNT(*) AS v FROM accounts", ()),
        ]
        async with self._tx_lock:
            for key, sql, params in queries:
                async with self.conn.execute(sql, params) as cur:
                    stats[key] = int((await cur.fetchone())["v"])
        return stats

    # ---------- Persistent FSM Storage ----------

    async def fsm_get_state(self, storage_key: str) -> str | None:
        async with self._tx_lock:
            async with self.conn.execute(
                "SELECT state FROM fsm_states WHERE storage_key = ?",
                (storage_key,),
            ) as cur:
                row = await cur.fetchone()
                if not row or row["state"] is None:
                    return None
                return str(row["state"])

    async def fsm_set_state(self, storage_key: str, state: str | None) -> None:
        now = utc_now_iso()
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                if state is None:
                    async with self.conn.execute(
                        "SELECT data FROM fsm_states WHERE storage_key = ?",
                        (storage_key,),
                    ) as cur:
                        row = await cur.fetchone()
                    if row is None:
                        await self.conn.execute("COMMIT")
                        return
                    if str(row["data"]) in ("", "{}"):
                        await self.conn.execute(
                            "DELETE FROM fsm_states WHERE storage_key = ?",
                            (storage_key,),
                        )
                    else:
                        await self.conn.execute(
                            "UPDATE fsm_states SET state = NULL, updated_at = ? WHERE storage_key = ?",
                            (now, storage_key),
                        )
                else:
                    await self.conn.execute(
                        """
                        INSERT INTO fsm_states(storage_key, state, data, updated_at)
                        VALUES (?, ?, '{}', ?)
                        ON CONFLICT(storage_key) DO UPDATE SET
                            state = excluded.state,
                            updated_at = excluded.updated_at
                        """,
                        (storage_key, state, now),
                    )
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise

    async def fsm_get_data(self, storage_key: str) -> dict[str, Any]:
        async with self._tx_lock:
            async with self.conn.execute(
                "SELECT data FROM fsm_states WHERE storage_key = ?",
                (storage_key,),
            ) as cur:
                row = await cur.fetchone()
        if not row or not row["data"]:
            return {}
        try:
            loaded = json.loads(str(row["data"]))
            return dict(loaded) if isinstance(loaded, dict) else {}
        except Exception:
            return {}

    async def fsm_set_data(self, storage_key: str, data: Mapping[str, Any]) -> None:
        now = utc_now_iso()
        payload = json.dumps(dict(data), ensure_ascii=False)
        async with self._tx_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                if payload == "{}":
                    async with self.conn.execute(
                        "SELECT state FROM fsm_states WHERE storage_key = ?",
                        (storage_key,),
                    ) as cur:
                        row = await cur.fetchone()
                    if row is None:
                        await self.conn.execute("COMMIT")
                        return
                    if row["state"] is None:
                        await self.conn.execute(
                            "DELETE FROM fsm_states WHERE storage_key = ?",
                            (storage_key,),
                        )
                    else:
                        await self.conn.execute(
                            "UPDATE fsm_states SET data = '{}', updated_at = ? WHERE storage_key = ?",
                            (now, storage_key),
                        )
                else:
                    await self.conn.execute(
                        """
                        INSERT INTO fsm_states(storage_key, state, data, updated_at)
                        VALUES (?, NULL, ?, ?)
                        ON CONFLICT(storage_key) DO UPDATE SET
                            data = excluded.data,
                            updated_at = excluded.updated_at
                        """,
                        (storage_key, payload, now),
                    )
                await self.conn.execute("COMMIT")
            except Exception:
                if self.conn.in_transaction:
                    await self.conn.execute("ROLLBACK")
                raise
