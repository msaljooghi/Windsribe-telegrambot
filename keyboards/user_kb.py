from __future__ import annotations

from typing import Any

from aiogram.types import (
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


def main_menu_kb(*, is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BTN_BUY), KeyboardButton(text=BTN_ORDERS)],
        [KeyboardButton(text=BTN_WALLET), KeyboardButton(text=BTN_RULES)],
        [KeyboardButton(text=BTN_SUPPORT)],
    ]
    if is_admin:
        rows.append([KeyboardButton(text=BTN_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def cancel_inline_kb(callback_data: str = "cancel_flow") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ انصراف", callback_data=callback_data)]]
    )


def plans_list_kb(plans: list[dict[str, Any]], *, in_stock: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    status = "موجود" if in_stock else "ناموجود"
    for p in plans:
        text = f"{p['name']} — {format_toman(int(p['price']))} ({status})"
        rows.append(
            [InlineKeyboardButton(text=text, callback_data=f"plan:view:{p['id']}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plan_detail_kb(plan_id: int, *, in_stock: bool, can_afford: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if in_stock:
        if can_afford:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="✅ تایید و خرید با کیف پول",
                        callback_data=f"plan:buy:{plan_id}",
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="💳 شارژ کیف پول",
                        callback_data="wallet:topup",
                    )
                ]
            )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت به لیست پلن‌ها", callback_data="plan:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def wallet_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 شارژ کیف پول (کارت به کارت)", callback_data="wallet:topup")],
        ]
    )


def topup_confirm_amount_kb() -> InlineKeyboardMarkup:
    presets = [50000, 100000, 200000, 500000]
    rows = [
        [
            InlineKeyboardButton(
                text=f"{presets[0]:,}", callback_data=f"topup:preset:{presets[0]}"
            ),
            InlineKeyboardButton(
                text=f"{presets[1]:,}", callback_data=f"topup:preset:{presets[1]}"
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"{presets[2]:,}", callback_data=f"topup:preset:{presets[2]}"
            ),
            InlineKeyboardButton(
                text=f"{presets[3]:,}", callback_data=f"topup:preset:{presets[3]}"
            ),
        ],
        [InlineKeyboardButton(text="❌ انصراف", callback_data="cancel_flow")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def orders_list_kb(orders: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for o in orders:
        text = f"سفارش #{o['id']} — {o['plan_name']}"
        rows.append(
            [InlineKeyboardButton(text=text, callback_data=f"order:view:{o['id']}")]
        )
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
            [InlineKeyboardButton(text="📦 بازگشت به سفارش", callback_data=f"order:view:{order_id}")],
        ]
    )
