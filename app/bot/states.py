from aiogram.fsm.state import State, StatesGroup


class ResumeStates(StatesGroup):
    waiting = State()


class FilterStates(StatesGroup):
    keywords = State()
    location = State()
    employment = State()
    schedule = State()
    experience = State()


class PurchaseStates(StatesGroup):
    pin = State()


class InterviewStates(StatesGroup):
    answer = State()


class AuthStates(StatesGroup):
    reg_login = State()
    reg_password = State()
    reg_email = State()
    reg_email_code = State()
    reg_name = State()
    login_ident = State()
    login_email = State()
    login_password = State()


class ChatStates(StatesGroup):
    active = State()
