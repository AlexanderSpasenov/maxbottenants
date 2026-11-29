from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class DialogState:
    step: str
    context: dict[str, Any]


START = "start"
CHOOSE_ROLE = "choose_role"
ENTER_ADMIN_TOKEN = "enter_admin_token"
REGISTER_SALON_NAME = "register_salon_name"
REGISTER_SALON_CITY = "register_salon_city"
CHOOSE_TENANT = "choose_tenant"
MENU = "menu"
CHOOSE_SERVICE = "choose_service"
CHOOSE_MASTER = "choose_master"
ENTER_DATE = "enter_date"
ENTER_TIME = "enter_time"
CHOOSE_SLOT = "choose_slot"
ENTER_NAME = "enter_name"
ENTER_PHONE = "enter_phone"
CONFIRM = "confirm"
AWAITING_SALON = "awaiting_salon"

# Owner catalog wizard
OWNER_CATALOG_MENU = "owner_catalog_menu"
OWNER_SERVICE_LIST = "owner_service_list"
OWNER_SERVICE_NAME = "owner_service_name"
OWNER_SERVICE_PRICE = "owner_service_price"
OWNER_SERVICE_DURATION = "owner_service_duration"
OWNER_SERVICE_BUFFER = "owner_service_buffer"
OWNER_SERVICE_MASTERS = "owner_service_masters"
OWNER_MASTER_LIST = "owner_master_list"
OWNER_MASTER_NAME = "owner_master_name"
OWNER_SCHEDULE_MASTER = "owner_schedule_master"
OWNER_SCHEDULE_MENU = "owner_schedule_menu"
OWNER_SCHEDULE_DAYS = "owner_schedule_days"
OWNER_SCHEDULE_START = "owner_schedule_start"
OWNER_SCHEDULE_END = "owner_schedule_end"
OWNER_EXCEPTION_DATE = "owner_exception_date"
OWNER_EXCEPTION_TYPE = "owner_exception_type"
OWNER_EXCEPTION_START = "owner_exception_start"
OWNER_EXCEPTION_END = "owner_exception_end"
OWNER_EXCEPTION_LIST = "owner_exception_list"


def initial_state() -> DialogState:
    return DialogState(step=START, context={})


def reset_booking_context(context: dict[str, Any]) -> dict[str, Any]:
    keep = {k: context.get(k) for k in ["tenant_slug"] if context.get(k) is not None}
    return keep
