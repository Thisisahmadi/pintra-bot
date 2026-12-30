from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class OnboardingStates(StatesGroup):
    waiting_full_name = State()
    waiting_mobile = State()
    waiting_referrer_mobile = State()


class LinkAccountStates(StatesGroup):
    waiting_username = State()


class CustomPlanStates(StatesGroup):
    waiting_gb = State()
    waiting_days = State()
    confirm = State()


class WalletTopupStates(StatesGroup):
    waiting_amount = State()


class AdminAddUserStates(StatesGroup):
    waiting_tg_id = State()
    waiting_vpn_username = State()


class AdminBulkStates(StatesGroup):
    waiting_base = State()
    waiting_count_start = State()
    waiting_recipient = State()
