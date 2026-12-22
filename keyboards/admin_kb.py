from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils import format_toman


def admin_menu_kb(pending_topups: int = 0, pending_2fa: int = 0) -> InlineKeyboardMarkup:
    topup_badge = f" ({pending_topups})" if pending_topups > 0 else ""
    twofa_badge = f" ({pending_2fa})" if pending_2fa > 0 else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 آمار و گزارش", callback_data="adm:stats"),
                InlineKeyboardButton(text="📋 مدیریت پلن‌ها", callback_data="adm:plans"),
            ],
            [
                InlineKeyboardButton(text="🔑 مدیریت اکانت‌ها", callback_data="adm:accounts"),
                InlineKeyboardButton(text="👤 مدیریت کاربران", callback_data="adm:users"),
            ],
            [
                InlineKeyboardButton(
                    text=f"💳 شارژهای در انتظار{topup_badge}",
                    callback_data="adm:topups",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🔐 درخواست‌های 2FA{twofa_badge}",
                    callback_data="adm:2fa_queue",
                ),
            ],
            [
                InlineKeyboardButton(text="⚙️ تنظیمات ربات", callback_data="adm:settings"),
                InlineKeyboardButton(text="📢 ارسال همگانی", callback_data="adm:broadcast"),
            ],
        ]
    )


def admin_back_kb(target: str = "adm:menu", text: str = "🔙 بازگشت به پنل مدیریت") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=target)]]
    )


def admin_plans_kb(plans: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ افزودن پلن جدید", callback_data="adm:plan:add")]
    ]
    for p in plans:
        state = "🟢" if p["is_active"] else "🔴"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{state} {p['name']} | {format_toman(int(p['price']))}",
                    callback_data=f"adm:plan:view:{p['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_plan_detail_kb(plan_id: int, is_active: bool) -> InlineKeyboardMarkup:
    toggle_text = "🔴 غیرفعال کردن" if is_active else "🟢 فعال کردن"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✏️ تغییر نام", callback_data=f"adm:plan:edit:{plan_id}:name"),
                InlineKeyboardButton(text="💵 تغییر قیمت", callback_data=f"adm:plan:edit:{plan_id}:price"),
            ],
            [
                InlineKeyboardButton(text="📅 تغییر مدت", callback_data=f"adm:plan:edit:{plan_id}:duration_days"),
                InlineKeyboardButton(text="🔐 تغییر سقف 2FA", callback_data=f"adm:plan:edit:{plan_id}:max_2fa_requests"),
            ],
            [
                InlineKeyboardButton(text="📝 تغییر توضیحات", callback_data=f"adm:plan:edit:{plan_id}:description"),
            ],
            [
                InlineKeyboardButton(text=toggle_text, callback_data=f"adm:plan:toggle:{plan_id}"),
                InlineKeyboardButton(text="🗑 حذف پلن", callback_data=f"adm:plan:del:{plan_id}"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت به پلن‌ها", callback_data="adm:plans")],
        ]
    )


def admin_accounts_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ افزودن تکی اکانت", callback_data="adm:acc:add")],
            [InlineKeyboardButton(text="📥 افزودن دسته‌ای (Bulk)", callback_data="adm:acc:bulk")],
            [InlineKeyboardButton(text="📄 مشاهده لیست اکانت‌ها", callback_data="adm:acc:list:0")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:menu")],
        ]
    )


def admin_accounts_list_kb(
    accounts: list[dict[str, Any]],
    page: int,
    has_next: bool,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for a in accounts:
        state = "🟢" if a["is_active"] else "🔴"
        totp = "⚡TOTP" if a.get("totp_secret") else "👤دستی"
        text = f"{state} #{a['id']} {a['username']} (فروش: {a['used_count']}) {totp}"
        rows.append(
            [InlineKeyboardButton(text=text, callback_data=f"adm:acc:view:{a['id']}")]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="⬅️ قبلی",
                callback_data=f"adm:acc:list:{page - 1}",
            )
        )
    if has_next:
        nav.append(
            InlineKeyboardButton(
                text="➡️ بعدی",
                callback_data=f"adm:acc:list:{page + 1}",
            )
        )
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:accounts")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_account_detail_kb(account_id: int, is_active: bool) -> InlineKeyboardMarkup:
    toggle_text = "🔴 غیرفعال کردن" if is_active else "🟢 فعال کردن"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔐 ثبت/تغییر کلید TOTP",
                    callback_data=f"adm:acc:totp:{account_id}",
                )
            ],
            [
                InlineKeyboardButton(text=toggle_text, callback_data=f"adm:acc:toggle:{account_id}"),
                InlineKeyboardButton(text="🗑 حذف اکانت", callback_data=f"adm:acc:del:{account_id}"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:acc:list:0")],
        ]
    )


def admin_topup_action_kb(topup_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ تایید و شارژ", callback_data=f"adm:topup:ok:{topup_id}"),
                InlineKeyboardButton(text="❌ رد درخواست", callback_data=f"adm:topup:no:{topup_id}"),
            ]
        ]
    )


def admin_2fa_action_kb(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✍️ ارسال کد 2FA", callback_data=f"adm:2fa:reply:{request_id}"),
                InlineKeyboardButton(text="❌ رد درخواست", callback_data=f"adm:2fa:reject:{request_id}"),
            ]
        ]
    )


def admin_user_detail_kb(user_id: int, is_blocked: bool) -> InlineKeyboardMarkup:
    block_text = "✅ رفع مسدودی" if is_blocked else "🚫 مسدود کردن"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕/➖ تغییر موجودی",
                    callback_data=f"adm:user:balance:{user_id}",
                ),
                InlineKeyboardButton(
                    text=block_text,
                    callback_data=f"adm:user:block:{user_id}",
                ),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="adm:menu")],
        ]
    )


def admin_settings_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 شماره کارت", callback_data="adm:set:card_number")],
            [InlineKeyboardButton(text="👤 نام صاحب کارت", callback_data="adm:set:card_holder")],
            [InlineKeyboardButton(text="💵 حداقل مبلغ شارژ", callback_data="adm:set:min_topup")],
            [InlineKeyboardButton(text="📞 آیدی پشتیبانی", callback_data="adm:set:support_username")],
            [InlineKeyboardButton(text="👋 پیام خوش‌آمدگویی", callback_data="adm:set:welcome_message")],
            [InlineKeyboardButton(text="📌 متن قوانین و راهنما", callback_data="adm:set:rules_message")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:menu")],
        ]
    )


def skip_or_cancel_kb(skip_cb: str, cancel_cb: str = "adm:menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏭ رد کردن", callback_data=skip_cb)],
            [InlineKeyboardButton(text="❌ انصراف", callback_data=cancel_cb)],
        ]
    )
