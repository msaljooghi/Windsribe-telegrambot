from aiogram.fsm.state import State, StatesGroup


class TopUpStates(StatesGroup):
    choosing_amount = State()
    waiting_amount = State()
    viewing_payment = State()
    confirming_cancel_payment = State()
    waiting_receipt = State()


class AdminAddCategoryStates(StatesGroup):
    waiting_name = State()
    waiting_style = State()
    waiting_description = State()


class AdminEditCategoryStates(StatesGroup):
    waiting_value = State()


class AdminAddPlanStates(StatesGroup):
    waiting_name = State()
    waiting_price = State()
    waiting_2fa_limit = State()
    waiting_duration = State()
    waiting_description = State()


class AdminEditPlanStates(StatesGroup):
    waiting_value = State()


class AdminAddAccountStates(StatesGroup):
    waiting_username = State()
    waiting_password = State()
    waiting_totp = State()
    waiting_expiry = State()


class AdminBulkImportStates(StatesGroup):
    waiting_lines = State()


class AdminEditAccountTotpStates(StatesGroup):
    waiting_secret = State()


class AdminEditAccountExpiryStates(StatesGroup):
    waiting_expiry = State()


class AdminTwoFAReplyStates(StatesGroup):
    waiting_code = State()


class AdminRejectTopUpStates(StatesGroup):
    waiting_reason = State()


class AdminUserSearchStates(StatesGroup):
    waiting_query = State()
    waiting_balance_delta = State()


class AdminSettingStates(StatesGroup):
    waiting_value = State()


class AdminBroadcastStates(StatesGroup):
    waiting_message = State()
    confirming_send = State()
