from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils import format_expiry_short, format_toman


def style_badge(style: str | None) -> str:
    return {
        "danger": "🔴 قرمز",
        "success": "🟢 سبز",
        "primary": "🔵 آبی",
    }.get((style or "").strip().lower(), "⚫ پیش‌فرض")


def style_dot(style: str | None) -> str:
    return {
        "danger": "🟥",
        "success": "🟩",
        "primary": "🟦",
    }.get((style or "").strip().lower(), "⬛")


def admin_menu_kb(pending_topups: int = 0, pending_2fa: int = 0) -> InlineKeyboardMarkup:
    topup_badge = f" ({pending_topups})" if pending_topups > 0 else ""
    twofa_badge = f" ({pending_2fa})" if pending_2fa > 0 else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 آمار و گزارش", callback_data="adm:stats"),
                InlineKeyboardButton(text="📋 مدیریت محصولات", callback_data="adm:cats"),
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


def admin_style_picker_kb(prefix: str, cancel_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="قرمز", callback_data=f"{prefix}:danger", style="danger"),
                InlineKeyboardButton(text="سبز", callback_data=f"{prefix}:success", style="success"),
            ],
            [
                InlineKeyboardButton(text="آبی", callback_data=f"{prefix}:primary", style="primary"),
                InlineKeyboardButton(text="پیش‌فرض", callback_data=f"{prefix}:none"),
            ],
            [InlineKeyboardButton(text="❌ انصراف", callback_data=cancel_cb)],
        ]
    )


def admin_categories_kb(categories: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="➕ افزودن نوع محصول جدید", callback_data="adm:cat:add")]
    ]
    for c in categories:
        state = "🟢" if c["is_active"] else "🔴"
        dot = style_dot(c.get("button_style"))
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{state}{dot} {c['name']} ({c['plans_count']} قیمت)",
                    callback_data=f"adm:cat:view:{c['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_category_detail_kb(
    category_id: int, is_active: bool, plans_count: int
) -> InlineKeyboardMarkup:
    toggle_text = "🔴 غیرفعال کردن" if is_active else "🟢 فعال کردن"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"📦 مدیریت قیمت‌ها و تعداد کاربر ({plans_count})",
                    callback_data=f"adm:cat:plans:{category_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="➕ افزودن قیمت/تعداد کاربر جدید",
                    callback_data=f"adm:plan:add:{category_id}",
                )
            ],
            [
                InlineKeyboardButton(text="✏️ تغییر نام", callback_data=f"adm:cat:edit:{category_id}:name"),
                InlineKeyboardButton(text="🎨 رنگ دکمه", callback_data=f"adm:cat:style:{category_id}"),
            ],
            [
                InlineKeyboardButton(text="📝 توضیحات", callback_data=f"adm:cat:edit:{category_id}:description"),
                InlineKeyboardButton(text="🔢 ترتیب نمایش", callback_data=f"adm:cat:edit:{category_id}:sort_order"),
            ],
            [
                InlineKeyboardButton(text=toggle_text, callback_data=f"adm:cat:toggle:{category_id}"),
                InlineKeyboardButton(text="🗑 حذف نوع محصول", callback_data=f"adm:cat:del:{category_id}"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت به نوع محصولات", callback_data="adm:cats")],
        ]
    )


def admin_category_plans_kb(
    category_id: int, plans: list[dict[str, Any]]
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="➕ افزودن قیمت/تعداد کاربر جدید",
                callback_data=f"adm:plan:add:{category_id}",
            )
        ]
    ]
    for p in plans:
        state = "🟢" if p["is_active"] else "🔴"
        dot = style_dot(p.get("button_style"))
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{state}{dot} {p['name']} — {format_toman(int(p['price']))}",
                    callback_data=f"adm:plan:view:{p['id']}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به نوع محصول",
                callback_data=f"adm:cat:view:{category_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_plan_detail_kb(
    plan_id: int, category_id: int | None, is_active: bool
) -> InlineKeyboardMarkup:
    toggle_text = "🔴 غیرفعال کردن" if is_active else "🟢 فعال کردن"
    back_cb = f"adm:cat:plans:{category_id}" if category_id is not None else "adm:cats"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✏️ تغییر نام", callback_data=f"adm:plan:edit:{plan_id}:name"),
                InlineKeyboardButton(text="💵 تغییر قیمت", callback_data=f"adm:plan:edit:{plan_id}:price"),
            ],
            [
                InlineKeyboardButton(text="🔐 تغییر سقف 2FA", callback_data=f"adm:plan:edit:{plan_id}:max_2fa_requests"),
                InlineKeyboardButton(text="📅 تغییر مدت", callback_data=f"adm:plan:edit:{plan_id}:duration_days"),
            ],
            [
                InlineKeyboardButton(text="🎨 رنگ دکمه", callback_data=f"adm:plan:style:{plan_id}"),
                InlineKeyboardButton(text="🔢 ترتیب نمایش", callback_data=f"adm:plan:edit:{plan_id}:sort_order"),
            ],
            [
                InlineKeyboardButton(text="📝 توضیحات", callback_data=f"adm:plan:edit:{plan_id}:description"),
                InlineKeyboardButton(text="📂 تغییر نوع محصول", callback_data=f"adm:plan:movecat:{plan_id}"),
            ],
            [
                InlineKeyboardButton(text=toggle_text, callback_data=f"adm:plan:toggle:{plan_id}"),
                InlineKeyboardButton(text="🗑 حذف پلن", callback_data=f"adm:plan:del:{plan_id}"),
            ],
            [InlineKeyboardButton(text="🔙 بازگشت به لیست قیمت‌ها", callback_data=back_cb)],
        ]
    )


def admin_move_plan_category_kb(
    plan_id: int, categories: list[dict[str, Any]]
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"{style_dot(c.get('button_style'))} {c['name']}",
                callback_data=f"adm:plan:setcat:{plan_id}:{c['id']}",
            )
        ]
        for c in categories
    ]
    rows.append([InlineKeyboardButton(text="❌ انصراف", callback_data=f"adm:plan:view:{plan_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
        exp_badge = format_expiry_short(a.get("expires_at"))
        text = f"{state} #{a['id']} {a['username']} (فروش: {a['used_count']}){exp_badge} {totp}"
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
                InlineKeyboardButton(
                    text="📅 ثبت/تغییر تاریخ انقضا",
                    callback_data=f"adm:acc:expiry:{account_id}",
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
            [InlineKeyboardButton(text="💳 متن مشخصات واریز", callback_data="adm:set:payment_info_template")],
            [InlineKeyboardButton(text="📦 متن جزئیات محصول", callback_data="adm:set:plan_detail_template")],
            [InlineKeyboardButton(text="👋 پیام خوش‌آمدگویی", callback_data="adm:set:welcome_message")],
            [InlineKeyboardButton(text="📌 متن قوانین و راهنما", callback_data="adm:set:rules_message")],
            [InlineKeyboardButton(text="🔙 بازگشت", callback_data="adm:menu")],
        ]
    )


def admin_setting_edit_kb(key: str, *, can_reset: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if can_reset:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 بازگردانی به متن پیش‌فرض",
                    callback_data=f"adm:setreset:{key}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="↩️ بازگشت", callback_data="adm:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_broadcast_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تأیید و ارسال به همه",
                    callback_data="adm:broadcast:confirm",
                    style="success",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ تغییر پیام",
                    callback_data="adm:broadcast",
                ),
                InlineKeyboardButton(
                    text="❌ لغو",
                    callback_data="adm:broadcast:cancel",
                    style="danger",
                ),
            ],
        ]
    )


def skip_or_cancel_kb(skip_cb: str, cancel_cb: str = "adm:menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏭ رد کردن", callback_data=skip_cb)],
            [InlineKeyboardButton(text="❌ انصراف", callback_data=cancel_cb)],
        ]
    )
