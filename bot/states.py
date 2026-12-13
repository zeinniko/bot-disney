from aiogram.fsm.state import State, StatesGroup


class MenuState(StatesGroup):
    chpass_only = State()
    chpass_signout = State()
    lookup_kick = State()
    auto_login_tv = State()
    create_profiles_pin = State()
    create_profiles_no_pin = State()