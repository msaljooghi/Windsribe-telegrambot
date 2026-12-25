from __future__ import annotations

import re
from typing import Any

from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from utils import format_toman

BTN_BUY = "🛒 خرید اکانت"
BTN_ORDERS = "📦 سفارش‌های من"
BTN_WALLET = "💰 کیف پول و شارژ"
BTN_RULES = "📌 قوانین و راهنما"
BTN_SUPPORT = "📞 پشتیبانی"
BTN_ADMIN = "🛠 پنل مدیریت"
BTN_HOME = "🏠 بازگشت به منوی اصلی"
BTN_BACK_PREV = "↩️ بازگشت"
BTN_CANCEL_PAYMENT = "❌ لغو پرداخت و بازگشت"
BTN_CANCEL_RECEIPT = "❌ لغو ارسال رسید و بازگشت"

ALL_MENU_BUTTONS: frozenset[str] = frozenset(
    {
        BTN_BUY,
        BTN_ORDERS,
        BTN_WALLET,
        BTN_RULES,
        BTN_SUPPORT,
        BTN_ADMIN,
        BTN_HOME,
        BTN_BACK_PREV,
        BTN_CANCEL_PAYMENT,
        BTN_CANCEL_RECEIPT,
    }
)

VALID_BUTTON_STYLES = frozenset({"danger", "success", "primary"})

TOPUP_PRESET_ROWS: tuple[tuple[int, int], ...] = (
    (1_000_000, 750_000),
    (500_000, 250_000),
    (200_000, 150_000),
    (125_000, 100_000),
    (75_000, 50_000),
)


def clean_style(style: str | None) -> str | None:
    if not style:
        return None
    s = style.strip().lower()
    return s if s in VALID_BUTTON_STYLES else None


def _ikb(text: str, callback_data: str, style: str | None = None) -> InlineKeyboardButton:
    s = clean_style(style)
    if s:
        return InlineKeyboardButton(text=text, callback_data=callback_data, style=s)
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def main_menu_kb(*, is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_BUY, style="success")],
        [KeyboardButton(text=BTN_ORDERS), KeyboardButton(text=BTN_WALLET)],
        [KeyboardButton(text=BTN_RULES), KeyboardButton(text=BTN_SUPPORT)],
    ]
    if is_admin:
        rows.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def back_prev_reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_BACK_PREV, style="primary")]],
        resize_keyboard=True,
    )


def cancel_payment_reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL_PAYMENT, style="primary")]],
        resize_keyboard=True,
    )


def cancel_receipt_reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL_RECEIPT, style="primary")]],
        resize_keyboard=True,
    )


def confirm_cancel_payment_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _ikb("❌ خیر", "topup:cancel_no", "success"),
                _ikb("✅ بله", "topup:cancel_yes", "danger"),
            ]
        ]
    )


def cancel_inline_kb(callback_data: str = "cancel_flow") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="↩️ بازگشت", callback_data=callback_data)]]
    )


def categories_list_kb(categories: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for c in categories:
        rows.append(
            [_ikb(str(c["name"]), f"cat:view:{c['id']}", c.get("button_style"))]
        )
    rows.append([InlineKeyboardButton(text=BTN_HOME, callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def category_plans_kb(
    plans: list[dict[str, Any]], *, in_stock: bool = True
) -> InlineKeyboardMarkup:
    """Two-column RTL table matching the requested screenshot layout.

    Left column: price (💲 مبلغ)
    Right column: product/user-count name (🛍 محصول)
    Single back button goes to categories list.
    """
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="💲 مبلغ", callback_data="noop"),
            InlineKeyboardButton(text="🛍 محصول", callback_data="noop"),
        ]
    ]
    for p in plans:
        cb = f"plan:view:{p['id']}"
        plan_in_stock = in_stock and bool(p.get("in_stock", True))
        if plan_in_stock:
            style = p.get("button_style")
            name_text = str(p["name"])
        else:
            style = None
            name_text = f"{p['name']} (ناموجود)"
        rows.append(
            [
                _ikb(format_toman(int(p["price"])), cb, style),
                _ikb(name_text, cb, style),
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت به دسته‌بندی‌ها", callback_data="cat:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plan_detail_kb(
    plan_id: int,
    *,
    category_id: int | None,
    in_stock: bool,
    can_afford: bool,
    purchase_token: str | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if in_stock:
        if can_afford:
            token = (purchase_token or "").strip()
            if not token:
                raise ValueError("purchase_token is required when showing buy button")
            callback_data = f"plan:buy:{token}"
            if len(callback_data.encode("utf-8")) > 64:
                raise ValueError("purchase_token exceeds Telegram callback_data limit")
            rows.append(
                [
                    _ikb(
                        "✅ تایید و خرید با کیف پول",
                        callback_data,
                        "success",
                    )
                ]
            )
        else:
            rows.append(
                [
                    _ikb(
                        "💳 شارژ کیف پول",
                        f"wallet:topup:{plan_id}",
                        "primary",
                    )
                ]
            )
    if category_id is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به لیست قیمت‌ها",
                    callback_data=f"cat:view:{category_id}",
                )
            ]
        )
    else:
        rows.append([InlineKeyboardButton(text="🔙 بازگشت به دسته‌بندی‌ها", callback_data="cat:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def wallet_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_ikb("💳 شارژ کیف پول (کارت به کارت)", "wallet:topup", "primary")],
            [InlineKeyboardButton(text=BTN_HOME, callback_data="home")],
        ]
    )


def topup_confirm_amount_kb(back_cb: str = "wallet:menu") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for left_amount, right_amount in TOPUP_PRESET_ROWS:
        rows.append(
            [
                InlineKeyboardButton(
                    text=format_toman(left_amount),
                    callback_data=f"topup:preset:{left_amount}",
                ),
                InlineKeyboardButton(
                    text=format_toman(right_amount),
                    callback_data=f"topup:preset:{right_amount}",
                ),
            ]
        )
    rows.append([InlineKeyboardButton(text="✍️ رقم دلخواه", callback_data="topup:custom")])
    rows.append([InlineKeyboardButton(text="↩️ بازگشت", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def payment_info_kb(card_number: str, amount_toman: int) -> InlineKeyboardMarkup:
    card_digits = re.sub(r"[^0-9]", "", card_number) or card_number.strip() or "-"
    amount_rial = str(int(amount_toman) * 10)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="کپی مبلغ",
                    copy_text=CopyTextButton(text=amount_rial),
                ),
                InlineKeyboardButton(
                    text="کپی شماره کارت",
                    copy_text=CopyTextButton(text=card_digits),
                ),
            ],
            [InlineKeyboardButton(text="ارسال رسید پرداخت", callback_data="topup:send_receipt")],
            [_ikb("↩️ بازگشت", "topup:back_to_amounts", "primary")],
        ]
    )


def orders_list_kb(orders: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for o in orders:
        text = f"سفارش #{o['id']} — {o['plan_name']}"
        rows.append(
            [InlineKeyboardButton(text=text, callback_data=f"order:view:{o['id']}")]
        )
    rows.append([InlineKeyboardButton(text=BTN_HOME, callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def order_detail_kb(order_id: int, *, has_totp: bool) -> InlineKeyboardMarkup:
    label = "🔐 دریافت کد 2FA (خودکار)" if has_totp else "🔐 درخواست کد 2FA از ادمین"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"order:2fa:{order_id}")],
            [InlineKeyboardButton(text="🔙 بازگشت به سفارش‌ها", callback_data="order:list")],
        ]
    )


def delivery_2fa_kb(order_id: int, *, has_totp: bool) -> InlineKeyboardMarkup:
    label = "🔐 دریافت کد 2FA (آنی)" if has_totp else "🔐 درخواست کد 2FA"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"order:2fa:{order_id}")],
            [InlineKeyboardButton(text="📦 مشاهده جزئیات سفارش", callback_data=f"order:view:{order_id}")],
        ]
    )


def totp_refresh_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 دریافت کد جدید 2FA", callback_data=f"order:2fa:{order_id}")],
            [InlineKeyboardButton(text="🔙 بازگشت به سفارش", callback_data=f"order:view:{order_id}")],
        ]
    )
