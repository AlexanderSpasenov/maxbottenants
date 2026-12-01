from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.crypto import encrypt_value, mask_phone
from app.models.booking import Booking
from app.repositories.booking_repository import BookingRepository
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.customer_profile_repository import CustomerProfileRepository
from app.repositories.dialog_session_repository import DialogSessionRepository
from app.repositories.outbox_repository import OutboxRepository
from app.repositories.schedule_repository import ScheduleRepository
from app.repositories.tenant_link_repository import TenantLinkRepository
from app.repositories.tenant_member_repository import TenantMemberRepository
from app.repositories.tenant_repository import TenantRepository
from app.services.dialogs import state_machine as sm

logger = logging.getLogger(__name__)


class DialogService:
    def __init__(self, db: Session):
        self.db = db
        self.tenants = TenantRepository(db)
        self.links = TenantLinkRepository(db)
        self.members = TenantMemberRepository(db)
        self.sessions = DialogSessionRepository(db)
        self.catalog = CatalogRepository(db)
        self.bookings = BookingRepository(db)
        self.customers = CustomerProfileRepository(db)
        self.outbox = OutboxRepository(db)
        self.schedule = ScheduleRepository(db)

    def handle_event(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        event_type = str(payload.get("update_type") or "unknown")
        if event_type == "message_created":
            return self._handle_message(payload)
        if event_type == "message_callback":
            return self._handle_callback(payload)
        if event_type == "bot_started":
            return self._handle_bot_started(payload)
        return []

    def _handle_bot_started(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Route MAX deep-link `bot_started` into the regular `/start` flow.

        MAX delivers `https://max.ru/<bot>?start=<slug>` as
        `{"update_type": "bot_started", "chat_id": ..., "user": {...},
        "payload": "<slug>"}`. Without this branch the event is ignored and the
        client never gets a menu.
        """
        from app.services.webhooks.normalizer import normalize_max_event

        n = normalize_max_event(payload)
        chat_id = int(n.get("chat_id") or 0)
        max_user_id = int(n.get("user_id") or 0)
        if not chat_id or not max_user_id:
            return []
        synthetic = {
            "update_type": "message_created",
            "message": {
                "chat_id": chat_id,
                "sender": {"user_id": max_user_id, "name": n.get("sender_name")},
                "body": {"text": str(n.get("text") or "/start").strip()},
            },
        }
        logger.info("bot_started routed as /start payload=%s", n.get("start_payload"))
        return self._handle_message(synthetic)

    def _handle_message(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        from app.services.webhooks.normalizer import normalize_max_event

        n = normalize_max_event(payload)
        chat_id = int(n.get("chat_id") or 0)
        max_user_id = int(n.get("user_id") or 0)
        text = str(n.get("text") or "").strip()
        if not chat_id or not max_user_id:
            return []

        session = self.sessions.get(chat_id)
        if session is None:
            session = self.sessions.upsert(
                chat_id=chat_id, max_user_id=max_user_id, current_step=sm.START, context={}
            )
        # Keep max_user_id in context for response routing
        sctx = dict(session.context or {})
        if sctx.get("max_user_id") != max_user_id:
            sctx["max_user_id"] = max_user_id
            session.context = sctx
            self.db.add(session)

        if text.startswith("/start") or text.lower() in {"/menu", "меню", "start"}:
            if text.startswith("/start"):
                return self._handle_start(session, chat_id, max_user_id, text)
            tenant = self._resolve_tenant(session)
            if tenant and tenant.status == "active":
                member = self.members.get_by_tenant_user(tenant.id, max_user_id)
                if member and member.role in {"owner", "admin"} and member.onboarding_shown_at is None:
                    return [self._owner_onboarding_message(chat_id, max_user_id, tenant, member)]
                self.sessions.upsert(
                    chat_id=chat_id,
                    max_user_id=max_user_id,
                    current_tenant_id=tenant.id,
                    current_step=sm.MENU,
                    context={"tenant_slug": tenant.slug, "role": member.role if member else "client"},
                )
                self.db.commit()
                return [self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=bool(member and member.role == "owner"))]
            return self._handle_start(session, chat_id, max_user_id, "/start")

        owner_response = self._handle_owner_action(chat_id, max_user_id, text)
        if owner_response is not None:
            self.db.commit()
            return owner_response

        return self._handle_text_step(session, chat_id, max_user_id, text)

    def _handle_start(self, session, chat_id: int, max_user_id: int, text: str):
        parts = text.split(maxsplit=1)
        token = parts[1].strip() if len(parts) > 1 else ""
        if token:
            link = self.links.get_by_token(token)
            if link and link.tenant:
                tenant = link.tenant
                if link.link_type == "client":
                    self.customers.upsert(tenant_id=tenant.id, max_user_id=max_user_id)
                    self.sessions.upsert(
                        chat_id=chat_id,
                        max_user_id=max_user_id,
                        current_tenant_id=tenant.id,
                        current_step=sm.MENU,
                        context={"tenant_slug": tenant.slug},
                    )
                    self.db.commit()
                    return [
                        self._menu_message(
                            chat_id, tenant.display_name, max_user_id, welcome=True
                        )
                    ]
                if link.link_type in {"owner", "admin"}:
                    valid = self.links.get_valid_by_token(token)
                    if valid is None:
                        self.db.commit()
                        return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Ссылка администратора недействительна, истекла или уже использована. Запросите новую одноразовую ссылку."}]
                    member = self.members.get_by_tenant_user(tenant.id, max_user_id)
                    if member is None:
                        member = self.members.create(tenant_id=tenant.id, max_user_id=max_user_id, role="owner")
                    self.links.mark_used(valid)
                    if member.onboarding_shown_at is None:
                        return [self._owner_onboarding_message(chat_id, max_user_id, tenant, member)]
                    self.sessions.upsert(
                        chat_id=chat_id,
                        max_user_id=max_user_id,
                        current_tenant_id=tenant.id,
                        current_step=sm.MENU,
                        context={"tenant_slug": tenant.slug, "role": "owner"},
                    )
                    self.db.commit()
                    return [self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=True)]
            tenant = self.tenants.get_by_slug(token)
            if tenant and tenant.status == "active":
                self.customers.upsert(tenant_id=tenant.id, max_user_id=max_user_id)
                self.sessions.upsert(
                    chat_id=chat_id,
                    max_user_id=max_user_id,
                    current_tenant_id=tenant.id,
                    current_step=sm.MENU,
                    context={"tenant_slug": tenant.slug},
                )
                self.db.commit()
                return [self._menu_message(chat_id, tenant.display_name, max_user_id, welcome=True)]

        # /start without token: return to selected salon menu if known.
        current = self._resolve_tenant(session)
        if current is not None and current.status == "active":
            member = self.members.get_by_tenant_user(current.id, max_user_id)
            if member and member.role in {"owner", "admin"} and member.onboarding_shown_at is None:
                return [self._owner_onboarding_message(chat_id, max_user_id, current, member)]
            self.sessions.upsert(
                chat_id=chat_id,
                max_user_id=max_user_id,
                current_tenant_id=current.id,
                current_step=sm.MENU,
                context={"tenant_slug": current.slug, "role": member.role if member else "client"},
            )
            self.db.commit()
            return [self._menu_message(chat_id, current.display_name, max_user_id, is_owner=bool(member and member.role == "owner"))]

        return self._welcome(chat_id, max_user_id, session)

    def _welcome(self, chat_id: int, max_user_id: int, session=None) -> list[dict[str, Any]]:
        tenants = self.tenants.list_active()
        ctx = {}
        if session is not None:
            ctx = dict(session.context or {})
        ctx.pop("admin_login", None)
        if session is not None:
            session.current_step = sm.CHOOSE_ROLE
            session.context = ctx
            self.db.add(session)
        else:
            self.sessions.upsert(chat_id=chat_id, max_user_id=max_user_id, current_step=sm.CHOOSE_ROLE, context=ctx)
        self.db.commit()
        text = (
            "БьютиЗапись — бот для записи к исполнителю услуги.\n"
            "Клиенты могут выбрать услугу и время, администраторы — управлять заявками и записывать клиентов.\n\n"
            "Кто вы?"
        )
        rows = [[("Я клиент", "role:client"), ("Я администратор", "role:owner")]]
        if not tenants:
            text += "\n\nПока нет активных исполнителей услуг. Администратор может зарегистрировать нового исполнителя услуги."
        return [{
            "chat_id": chat_id,
            "user_id": max_user_id,
            "text": text,
            "attachments": [self._kb(rows)],
        }]

    def _handle_role_choice(self, session, chat_id: int, max_user_id: int, text: str):
        if text == "role:client":
            tenants = self.tenants.list_active()
            if len(tenants) == 1:
                tenant = tenants[0]
                self.customers.upsert(tenant_id=tenant.id, max_user_id=max_user_id)
                member = self.members.get_by_tenant_user(tenant.id, max_user_id)
                self.sessions.upsert(
                    chat_id=chat_id, max_user_id=max_user_id, current_tenant_id=tenant.id,
                    current_step=sm.MENU,
                    context={"tenant_slug": tenant.slug, "role": member.role if member else "client"},
                )
                self.db.commit()
                return [
                    self._menu_message(
                        chat_id,
                        tenant.display_name,
                        max_user_id,
                        is_owner=bool(member and member.role == "owner"),
                        welcome=True,
                    )
                ]
            session.current_step = sm.CHOOSE_TENANT
            session.context = {"role": "client"}
            self.db.add(session)
            self.db.commit()
            lines = ["Выберите исполнителя услуги:"]
            rows = []
            for i, t in enumerate(tenants, start=1):
                rows.append([(f"{i}. {t.display_name}", str(i))])
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "\n".join(lines), "attachments": [self._kb(rows)]}]

        if text == "role:owner":
            session.current_step = sm.ENTER_ADMIN_TOKEN
            session.context = {"admin_login": True}
            self.db.add(session)
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "Вы не авторизовывались ранее, необходимо зарегистрировать исполнителя услуги",
                "attachments": [self._kb([
                    [("Зарегистрировать исполнителя услуги", "role:register")],
                    [("Назад", "role:back")],
                ])],
            }]

        if text == "role:register":
            return self._start_register_salon(chat_id, max_user_id, session)

        if text == "role:back":
            return self._welcome(chat_id, max_user_id, session)

        self.db.commit()
        return [{
            "chat_id": chat_id, "user_id": max_user_id,
            "text": "Выберите вариант кнопкой:",
            "attachments": [self._kb([[("Я клиент", "role:client"), ("Я администратор", "role:owner")]])],
        }]

    CITY_TZ = {
        "москва": "Europe/Moscow",
        "санкт-петербург": "Europe/Moscow",
        "спб": "Europe/Moscow",
        "казань": "Europe/Moscow",
        "нижний новгород": "Europe/Moscow",
        "самара": "Europe/Samara",
        "екатеринбург": "Asia/Yekaterinburg",
        "новосибирск": "Asia/Novosibirsk",
        "красноярск": "Asia/Krasnoyarsk",
        "иркутск": "Asia/Irkutsk",
        "владивосток": "Asia/Vladivostok",
        "калининград": "Europe/Kaliningrad",
        "сочи": "Europe/Moscow",
        "краснодар": "Europe/Moscow",
        "ростов-на-дону": "Europe/Moscow",
        "уфа": "Asia/Yekaterinburg",
        "челябинск": "Asia/Yekaterinburg",
        "омск": "Asia/Omsk",
        "пермь": "Asia/Yekaterinburg",
        "волгоград": "Europe/Volgograd",
    }

    def _city_timezone(self, city: str) -> str:
        c = (city or "").strip().lower()
        c = " ".join(c.split())
        return self.CITY_TZ.get(c, "Europe/Moscow")

    def _start_register_salon(self, chat_id: int, max_user_id: int, session=None) -> list[dict[str, Any]]:
        session = session or self.sessions.get(chat_id)
        self.sessions.upsert(
            chat_id=chat_id, max_user_id=max_user_id,
            current_tenant_id=None,
            current_step=sm.REGISTER_SALON_NAME,
            context={"register_salon": True},
        )
        self.db.commit()
        return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Введите название исполнителя услуги:"}]

    def _handle_register_salon_name(self, session, chat_id: int, max_user_id: int, text: str):
        name = (text or "").strip()
        if len(name) < 2:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Название слишком короткое. Введите название исполнителя услуги:"}]
        if len(name) > 255:
            name = name[:255].strip()
        session.current_step = sm.REGISTER_SALON_CITY
        session.context = {"register_salon": True, "register_name": name}
        self.db.add(session)
        self.db.commit()
        return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Введите город (например: Москва, Казань, Екатеринбург):"}]

    def _owner_onboarding_text(self, tenant_name: str) -> str:
        return (
            f"Исполнитель услуги «{tenant_name}» зарегистрирован.\n\n"
            "Чтобы клиенты могли записываться, настройте:\n"
            "• специалистов — добавьте их и укажите график работы;\n"
            "• услуги — добавьте услуги, которые оказывают специалисты, и привяжите услуги к специалистам.\n\n"
            "Начните с раздела «Услуги и специалисты»."
        )

    def _owner_readiness_message(self, chat_id: int, max_user_id: int, tenant) -> dict[str, Any]:
        services = self.catalog.list_all_services(tenant.id)
        masters = self.catalog.list_all_masters(tenant.id)
        active_services = [s for s in services if s.is_active]
        active_masters = [m for m in masters if m.is_active]
        masters_with_schedule = [m for m in active_masters if self.schedule.has_any_working_hours(tenant.id, m.id)]
        linked_services = []
        bookable_ids = {m.id for m in masters_with_schedule}
        for svc in active_services:
            linked_masters = self.catalog.list_service_masters(tenant.id, svc.id)
            if any(m.id in bookable_ids for m in linked_masters):
                linked_services.append(svc)
        checks = [
            ("Активные услуги", bool(active_services)),
            ("Активные специалисты", bool(active_masters)),
            ("График работы у специалистов", bool(masters_with_schedule)),
            ("Услуги привязаны к специалистам с графиком", bool(linked_services)),
        ]
        lines = [f"Проверка готовности: {tenant.display_name}", ""]
        for name, ok in checks:
            lines.append(f"{'✅' if ok else '⚠️'} {name}")
        if not all(ok for _, ok in checks):
            lines.append("")
            lines.append("Клиенты смогут записаться после настройки отмеченных пунктов.")
        else:
            lines.append("")
            lines.append("Базовая настройка готова: клиенты могут записываться.")
        return {"chat_id": chat_id, "user_id": max_user_id, "text": "\n".join(lines), "attachments": [self._kb([[("Услуги и специалисты","owner:catalog")],[("Меню","/menu")]])]}

    def _owner_onboarding_message(self, chat_id: int, max_user_id: int, tenant, member) -> dict[str, Any]:
        self.members.mark_onboarding_shown(member)
        self.sessions.upsert(
            chat_id=chat_id,
            max_user_id=max_user_id,
            current_tenant_id=tenant.id,
            current_step=sm.MENU,
            context={"tenant_slug": tenant.slug, "role": "owner"},
        )
        self.db.commit()
        return {
            "chat_id": chat_id,
            "user_id": max_user_id,
            "text": self._owner_onboarding_text(tenant.display_name),
            "attachments": [self._kb([[("Услуги и специалисты", "owner:catalog")], [("Ссылка для клиента", "owner:copy_link")], [("Меню", "/menu")]])],
        }

    def _handle_register_salon_city(self, session, chat_id: int, max_user_id: int, text: str):
        city = (text or "").strip()
        if len(city) < 2:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Введите город (например: Москва, Казань):"}]
        name = str((session.context or {}).get("register_name") or "").strip() or f"Исполнитель услуги {max_user_id}"
        tz = self._city_timezone(city)
        tenant = self.tenants.create_with_unique_slug(display_name=name, timezone=tz)
        member = self.members.create(tenant_id=tenant.id, max_user_id=max_user_id, role="owner")
        return [self._owner_onboarding_message(chat_id, max_user_id, tenant, member)]

    def _handle_admin_token(self, session, chat_id: int, max_user_id: int, text: str):
        token = text.strip()
        if token == "role:register":
            return self._start_register_salon(chat_id, max_user_id, session)
        if token == "role:back":
            return self._welcome(chat_id, max_user_id, session)
        if token.startswith("/start"):
            parts = token.split(maxsplit=1)
            token = parts[1].strip() if len(parts) > 1 else ""
        if not token:
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "Вы не авторизовывались ранее, необходимо зарегистрировать исполнителя услуги",
                "attachments": [self._kb([[("Зарегистрировать исполнителя услуги", "role:register")], [("Назад", "role:back")]])],
            }]

        link = self.links.get_by_token(token)
        if link and link.tenant and link.link_type in {"owner", "admin"}:
            valid = self.links.get_valid_by_token(token)
            if valid is None:
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Ссылка для администратора недействительна, истекла или уже использована. Запросите новую ссылку или зарегистрируйте исполнителя услуги.",
                    "attachments": [self._kb([[("Зарегистрировать исполнителя услуги", "role:register")], [("Назад", "role:back")]])],
                }]
            tenant = valid.tenant
            member = self.members.get_by_tenant_user(tenant.id, max_user_id)
            if member is None:
                member = self.members.create(tenant_id=tenant.id, max_user_id=max_user_id, role="owner")
            self.links.mark_used(valid)
            if member.onboarding_shown_at is None:
                return [self._owner_onboarding_message(chat_id, max_user_id, tenant, member)]
            self.sessions.upsert(
                chat_id=chat_id, max_user_id=max_user_id, current_tenant_id=tenant.id,
                current_step=sm.MENU,
                context={"tenant_slug": tenant.slug, "role": "owner"},
            )
            self.db.commit()
            return [self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=True)]

        self.db.commit()
        return [{
            "chat_id": chat_id, "user_id": max_user_id,
            "text": "Ссылка/идентификатор администратора не найдена. Для безопасности владельца используйте одноразовую ссылку-приглашение или зарегистрируйте нового исполнителя услуги.",
            "attachments": [self._kb([[("Зарегистрировать исполнителя услуги", "role:register")], [("Назад", "role:back")]])],
        }]

    @staticmethod
    def _kb(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
        return {
            "type": "inline_keyboard",
            "payload": {
                "buttons": [
                    [{"type": "callback", "text": text, "payload": payload} for text, payload in row]
                    for row in rows
                ]
            },
        }

    def _date_rows(self, tenant_tz: str, days: int = 7, *, tenant=None, ctx: dict | None = None) -> list[list[tuple[str, str]]]:
        from zoneinfo import ZoneInfo
        from datetime import datetime, timedelta
        tz = ZoneInfo(tenant_tz or "Europe/Moscow")
        now = datetime.now(tz).date()
        weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        rows: list[list[tuple[str, str]]] = []
        for i in range(days):
            d = now + timedelta(days=i)
            if tenant is not None and ctx and ctx.get("master_id"):
                master_uuid = uuid.UUID(ctx["master_id"])
                wh = self.schedule.list_working_hours(tenant.id, master_uuid, d.weekday())
                if not wh:
                    if self.schedule.has_schedule_configured(tenant.id, master_uuid):
                        continue
                exs = self.schedule.list_exceptions(tenant.id, master_uuid, d)
                if any(e.type == "day_off" for e in exs):
                    continue
            label = f"{d.strftime('%d.%m')} ({weekdays[d.weekday()]})"
            if i == 0:
                label = f"Сегодня {label}"
            elif i == 1:
                label = f"Завтра {label}"
            rows.append([(label, d.isoformat())])
        if not rows:
            rows = [[("Нет доступных дат", "date:manual")]]
        rows.append([("Другая дата", "date:manual")])
        return rows

    def _time_rows(self, tenant_tz: str, preferred_date: str | None = None, *, tenant=None, ctx: dict | None = None) -> list[list[tuple[str, str]]]:
        """Build the request-only time grid from the specialist's real schedule.

        The grid steps in 30-minute increments inside each actual working window
        (including tenant-wide hours), respecting service duration + buffer,
        day-off/blocked exceptions and existing bookings. The previous hardcoded
        10:00-20:00 grid hid valid evening slots (e.g. Варвара 06:00-23:30).
        """
        from datetime import datetime as dt
        from datetime import time as dt_time
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        ctx = ctx or {}
        tz = ZoneInfo(tenant_tz or "Europe/Moscow")
        now = dt.now(tz)
        today = now.date()
        selected = None
        if preferred_date:
            try:
                selected = dt.strptime(preferred_date, "%Y-%m-%d").date()
            except Exception:
                selected = None

        master_uuid = None
        if tenant is not None and ctx.get("master_id"):
            try:
                master_uuid = uuid.UUID(str(ctx["master_id"]))
            except Exception:
                master_uuid = None

        duration = max(int(ctx.get("duration_snapshot") or 0), 0)
        buffer = max(int(ctx.get("buffer_minutes") or 0), 0)
        busy_minutes = duration + buffer
        if busy_minutes <= 0:
            busy_minutes = 30
        busy_delta = timedelta(minutes=busy_minutes)

        windows: list[tuple] = []
        blocked: list[tuple] = []
        if selected is not None and tenant is not None:
            wh_rows = self.schedule.list_working_hours(tenant.id, master_uuid, selected.weekday())
            if wh_rows:
                windows = [(r.start_time, r.end_time) for r in wh_rows]
            elif master_uuid is None or not self.schedule.has_schedule_configured(
                tenant.id, master_uuid
            ):
                windows = [(dt_time(10, 0), dt_time(18, 0))]
            exceptions = self.schedule.list_exceptions(tenant.id, master_uuid, selected)
            if any(e.type == "day_off" for e in exceptions):
                windows = []
            blocked = [
                (e.start_time, e.end_time)
                for e in exceptions
                if e.type in {"blocked", "break", "exception"}
            ]
        elif selected is not None:
            windows = [(dt_time(10, 0), dt_time(18, 0))]

        rows: list[list[tuple[str, str]]] = []
        row: list[tuple[str, str]] = []
        step = timedelta(minutes=30)
        for start_t, end_t in windows:
            cursor = dt.combine(selected, start_t, tzinfo=tz)
            window_end = dt.combine(selected, end_t, tzinfo=tz)
            while cursor + busy_delta <= window_end:
                candidate_start = cursor
                candidate_end = cursor + busy_delta
                cursor += step

                # Do not offer past slots for today.
                if selected == today and candidate_start <= now:
                    continue

                blocked_hit = False
                for b_start_t, b_end_t in blocked:
                    b_start = dt.combine(selected, b_start_t, tzinfo=tz)
                    b_end = dt.combine(selected, b_end_t, tzinfo=tz)
                    if candidate_start < b_end and b_start < candidate_end:
                        blocked_hit = True
                        break
                if blocked_hit:
                    continue

                if tenant is not None and master_uuid is not None:
                    if self.bookings.has_conflicting_booking(
                        tenant_id=tenant.id,
                        master_id=master_uuid,
                        slot_start=candidate_start,
                        slot_end=candidate_end,
                    ):
                        continue
                    if not self._master_window_available(
                        tenant, master_uuid, candidate_start, candidate_end
                    ):
                        continue

                label = candidate_start.strftime("%H:%M")
                row.append((label, label))
                if len(row) == 3:
                    rows.append(row)
                    row = []

        if row:
            rows.append(row)
        if not rows:
            rows = [[("Нет доступного времени", "date:back")]]
        rows.append([("Другое время", "time:manual"), ("Другая дата", "date:back")])
        rows.append([("Назад", "back:master"), ("Меню", "/menu")])
        return rows

    @staticmethod
    def _slot_rows_from_ctx(ctx: dict, tenant) -> list[list[tuple[str, str]]]:
        slots = ctx.get("slots") or []
        tz = __import__("zoneinfo").ZoneInfo(getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow")
        rows = []
        row = []
        for i, iso in enumerate(slots, start=1):
            try:
                local = __import__("datetime").datetime.fromisoformat(iso).astimezone(tz)
                label = local.strftime("%H:%M")
            except Exception:
                label = iso
            row.append((label, str(i)))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([("Другая дата", "date:back")])
        return rows

    @staticmethod
    def _status_label(status: str | None) -> str:
        return {
            "awaiting_salon": "Ожидает подтверждения исполнителя услуги",
            "pending_confirmation": "Ожидает подтверждения исполнителя услуги",
            "confirmed": "Подтверждена",
            "rejected": "Отклонена",
            "expired": "Истекла",
            "cancelled": "Отменена",
            "completed": "Завершена",
            "no_show": "Клиент не пришёл",
        }.get(str(status or ""), str(status or "-"))

    def _tenant_client_link(self, tenant) -> str:
        from app.core.config import get_settings
        username = (get_settings().max_bot_username or "").strip().lstrip("@")
        slug = getattr(tenant, "slug", "")
        if username:
            return f"https://max.ru/{username}?start={slug}"
        return f"/start {slug}"

    def _menu_message(
        self,
        chat_id: int,
        tenant_name: str,
        user_id: int | None = None,
        is_owner: bool = False,
        tenant=None,
        welcome: bool = False,
    ) -> dict[str, Any]:
        if is_owner:
            rows = [[("Записать клиента", "1"), ("Все заявки", "owner:bookings")], [("Заявки администратора", "2")]]
            rows.append([("Ссылка для клиента", "owner:copy_link"), ("Услуги и специалисты", "owner:catalog")])
            rows.append([("Инструкция", "owner:instruction"), ("Проверка готовности", "owner:readiness")])
        else:
            rows = [[("Записаться", "1"), ("Мои заявки", "2")]]
        if welcome and not is_owner:
            text = (
                f"Добро пожаловать в «{tenant_name}»!\n"
                "Здесь можно записаться на услугу "
                "и посмотреть свои заявки.\n\n"
                "Выберите действие:"
            )
        else:
            text = (
                f"Исполнитель услуги: {tenant_name}\n"
                "Выберите действие:"
            )
        msg: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "attachments": [self._kb(rows)],
        }
        if user_id is not None:
            msg["user_id"] = user_id
        # stash tenant slug for copy-link handler via text? not needed, resolve by owner
        return msg

    def _handle_text_step(self, session, chat_id: int, max_user_id: int, text: str):
        step = session.current_step or sm.START
        ctx = dict(session.context or {})
        ctx["max_user_id"] = max_user_id

        if step == sm.CHOOSE_ROLE:
            return self._handle_role_choice(session, chat_id, max_user_id, text)
        if step == sm.ENTER_ADMIN_TOKEN:
            return self._handle_admin_token(session, chat_id, max_user_id, text)
        if step == sm.REGISTER_SALON_NAME:
            return self._handle_register_salon_name(session, chat_id, max_user_id, text)
        if step == sm.REGISTER_SALON_CITY:
            return self._handle_register_salon_city(session, chat_id, max_user_id, text)
        if step == sm.CHOOSE_TENANT:
            return self._choose_tenant(session, chat_id, max_user_id, text)

        tenant = self._resolve_tenant(session)
        if step and str(step).startswith("owner_"):
            owner_tenant = tenant or self._owner_tenant(max_user_id)
            return self._handle_owner_catalog_step(session, owner_tenant, chat_id, max_user_id, text, step, ctx)

        if tenant is None:
            session.current_step = sm.START
            session.context = {}
            self.db.add(session)
            self.db.commit()
            return self._welcome(chat_id, max_user_id, session)

        if step == sm.MENU:
            member = self.members.get_by_tenant_user(tenant.id, max_user_id)
            is_owner = bool(member and member.role == "owner")
            if text == "1":
                services = self.catalog.list_active_services(tenant.id)
                if not services:
                    self.db.commit()
                    return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Пока нет активных услуг."}]
                ctx = {
                    "tenant_slug": tenant.slug,
                    "services": [str(s.id) for s in services],
                    "role": member.role if member else "client",
                    "admin_created": bool(is_owner),
                }
                session.current_step = sm.CHOOSE_SERVICE
                session.context = ctx
                self.db.add(session)
                self.db.commit()
                rows = []
                for i, svc in enumerate(services, start=1):
                    label = f"{svc.name} — {svc.price}₽, {svc.duration_minutes} мин"
                    rows.append([(label[:60], str(i))])
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Выберите услугу для клиента:" if is_owner else "Выберите услугу:",
                    "attachments": [self._kb(rows)],
                }]
            if text in {"2", "client:bookings"}:
                return self._client_bookings(chat_id, max_user_id, tenant)
            if text == "owner:bookings" and is_owner:
                return self._owner_bookings_dates(chat_id, max_user_id)
            self.db.commit()
            return [self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=is_owner)]

        if step == sm.CHOOSE_SERVICE:
            return self._choose_service(session, tenant, chat_id, text, ctx, max_user_id)
        if step == sm.CHOOSE_MASTER:
            return self._choose_master(session, tenant, chat_id, text, ctx, max_user_id)
        if step == sm.CHOOSE_SLOT:
            return self._choose_slot(session, tenant, chat_id, max_user_id, text, ctx)
        if step == sm.ENTER_DATE:
            if text == "/menu":
                member=self.members.get_by_tenant_user(tenant.id, max_user_id)
                role=member.role if member else ctx.get("role","client")
                self.sessions.upsert(chat_id=chat_id, max_user_id=max_user_id, current_tenant_id=tenant.id, current_step=sm.MENU, context={"tenant_slug": tenant.slug, "role": role})
                self.db.commit()
                return [self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=role=="owner")]
            if text in {"back:master","back"}:
                session.current_step = sm.CHOOSE_MASTER
                session.context = ctx
                self.db.add(session); self.db.commit()
                masters = [uuid.UUID(m) for m in ctx.get("masters", [])]
                active = self.catalog.list_active_masters(tenant.id)
                rows=[]
                for i, mid in enumerate(masters, start=1):
                    m = next((x for x in active if x.id == mid), None)
                    rows.append([(m.display_name[:60] if m else "Специалист", str(i))])
                if len(masters) > 1:
                    rows.append([("Любой специалист", str(len(masters)+1))])
                rows.append([("Назад","back:service"),("Меню","/menu")])
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Выберите специалиста:", "attachments":[self._kb(rows)]}]
            if text == "date:manual":
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Введите дату в формате YYYY-MM-DD (например 2026-12-01).",
                }]
            normalized = self._normalize_date(text)
            if not normalized:
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Неверная дата. Выберите дату кнопкой или введите YYYY-MM-DD.",
                    "attachments": [self._kb(self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx))],
                }]
            # Disallow past dates in tenant timezone
            from zoneinfo import ZoneInfo
            from datetime import datetime as dt
            tz = ZoneInfo(getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow")
            today_dt = datetime.now(tz).date()
            if normalized < today_dt.isoformat():
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Эта дата уже прошла. Выберите другую дату.",
                    "attachments": [self._kb(self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx))],
                }]
            if ctx.get("master_id"):
                master_uuid = uuid.UUID(ctx["master_id"])
                d = dt.strptime(normalized, "%Y-%m-%d").date()
                wh = self.schedule.list_working_hours(tenant.id, master_uuid, d.weekday())
                no_work = (not wh) and self.schedule.has_schedule_configured(tenant.id, master_uuid)
                day_off = any(e.type == "day_off" for e in self.schedule.list_exceptions(tenant.id, master_uuid, d))
                if no_work or day_off:
                    self.db.commit()
                    return [{
                        "chat_id": chat_id, "user_id": max_user_id,
                        "text": "В этот день специалист не работает. Выберите другую дату.",
                        "attachments": [self._kb(self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx))],
                    }]
            ctx["preferred_date"] = normalized
            if tenant.booking_mode == "online_booking":
                return self._show_slots(session, tenant, chat_id, ctx, max_user_id)
            session.current_step = sm.ENTER_TIME
            session.context = ctx
            self.db.add(session)
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": f"Выберите время на {dt.strptime(normalized, '%Y-%m-%d').strftime('%d.%m.%Y')}:",
                "attachments": [self._kb(self._time_rows(getattr(tenant, "timezone", "Europe/Moscow"), normalized, tenant=tenant, ctx=ctx))],
            }]
        if step == sm.ENTER_TIME:
            if text == "/menu":
                member=self.members.get_by_tenant_user(tenant.id, max_user_id)
                role=member.role if member else ctx.get("role","client")
                self.sessions.upsert(chat_id=chat_id, max_user_id=max_user_id, current_tenant_id=tenant.id, current_step=sm.MENU, context={"tenant_slug": tenant.slug, "role": role})
                self.db.commit()
                return [self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=role=="owner")]
            if text in {"back:master","back"}:
                session.current_step = sm.CHOOSE_MASTER
                session.context = ctx
                self.db.add(session); self.db.commit()
                masters = [uuid.UUID(m) for m in ctx.get("masters", [])]
                active = self.catalog.list_active_masters(tenant.id)
                rows=[]
                for i, mid in enumerate(masters, start=1):
                    m = next((x for x in active if x.id == mid), None)
                    rows.append([(m.display_name[:60] if m else "Специалист", str(i))])
                if len(masters) > 1:
                    rows.append([("Любой специалист", str(len(masters)+1))])
                rows.append([("Назад","back:service"),("Меню","/menu")])
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Выберите специалиста:", "attachments":[self._kb(rows)]}]
            if text == "date:back":
                session.current_step = sm.ENTER_DATE
                session.context = ctx
                self.db.add(session)
                self.db.commit()
                date_rows = self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx)
                if date_rows and date_rows[-1] == [("Другая дата", "date:manual")]:
                    date_rows = date_rows[:-1] + [[("Другая дата", "date:manual")], [("Назад","back:master"),("Меню","/menu")]]
                else:
                    date_rows = date_rows + [[("Назад","back:master"),("Меню","/menu")]]
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Выберите дату:", "attachments": [self._kb(date_rows)]}]
            if text == "time:manual":
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Введите удобное время в формате HH:MM или HH:MM-HH:MM (например 12:30 или 12:30-14:00).",
                    "attachments": [self._kb(self._time_rows(getattr(tenant, "timezone", "Europe/Moscow"), ctx.get("preferred_date"), tenant=tenant, ctx=ctx))],
                }]
            normalized = self._normalize_time_range(text)
            if not normalized:
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Неверное время. Выберите кнопку или введите HH:MM / HH:MM-HH:MM.",
                    "attachments": [self._kb(self._time_rows(getattr(tenant, "timezone", "Europe/Moscow"), ctx.get("preferred_date"), tenant=tenant, ctx=ctx))],
                }]
            # block past time for today
            from zoneinfo import ZoneInfo
            from datetime import datetime as dt
            tz = ZoneInfo(getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow")
            now = datetime.now(tz)
            pref_date = ctx.get("preferred_date")
            if pref_date:
                try:
                    start_hm = normalized.split("-")[0].strip()
                    candidate = dt.strptime(f"{pref_date} {start_hm}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
                    if candidate <= now:
                        self.db.commit()
                        return [{
                            "chat_id": chat_id, "user_id": max_user_id,
                            "text": "Это время уже прошло. Выберите другое время.",
                            "attachments": [self._kb(self._time_rows(getattr(tenant, "timezone", "Europe/Moscow"), pref_date, tenant=tenant, ctx=ctx))],
                        }]
                except Exception:
                    pass
            # block master closures/schedule for request-only/manual time selection
            if ctx.get("master_id") and pref_date:
                probe = {**ctx, "preferred_time_range": normalized}
                ws, we = self._booking_window(tenant, probe)
                if ws and we:
                    master_uuid = uuid.UUID(ctx["master_id"])
                    conflict = self.bookings.has_conflicting_booking(tenant_id=tenant.id, master_id=master_uuid, slot_start=ws, slot_end=we)
                    if conflict or not self._master_window_available(
                        tenant, master_uuid, ws, we
                    ):
                        self.db.commit()
                        msg = "Это время недоступно у выбранного специалиста (закрыто или занято). Выберите другое время."
                        return [{
                            "chat_id": chat_id, "user_id": max_user_id,
                            "text": msg,
                            "attachments": [self._kb(self._time_rows(getattr(tenant, "timezone", "Europe/Moscow"), pref_date, tenant=tenant, ctx=ctx))],
                        }]
            ctx["preferred_time_range"] = normalized
            session.current_step = sm.ENTER_NAME
            session.context = ctx
            self.db.add(session)
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Как вас зовут?"}]
        if step == sm.ENTER_NAME:
            ctx["customer_name"] = text
            session.current_step = sm.ENTER_PHONE
            session.context = ctx
            self.db.add(session)
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Введите телефон для связи."}]
        if step == sm.ENTER_PHONE:
            phone = self._normalize_phone(text)
            if not phone:
                self.db.commit()
                return [
                    {
                        "chat_id": chat_id, "user_id": max_user_id,
                        "text": "Неверный телефон. Минимум 10 цифр.",
                    }
                ]
            ctx["customer_phone"] = phone
            session.current_step = sm.CONFIRM
            session.context = ctx
            self.db.add(session)
            self.db.commit()
            return [self._confirm_message(chat_id, ctx, max_user_id)]
        if step == sm.CONFIRM:
            if text.lower() in {"1", "да", "yes", "ok", "подтвердить"}:
                return self._create_booking(session, tenant, chat_id, max_user_id, ctx)
            if text.lower() in {"2", "нет", "no", "отмена"}:
                session.current_step = sm.MENU
                session.context = {"tenant_slug": tenant.slug}
                self.db.add(session)
                self.db.commit()
                return [
                    {"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка отменена."},
                    self._menu_message(chat_id, tenant.display_name, max_user_id),
                ]
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Отправьте 1 (да) или 2 (нет)."}]

        session.current_step = sm.MENU
        session.context = {"tenant_slug": tenant.slug}
        self.db.add(session)
        self.db.commit()
        return [self._menu_message(chat_id, tenant.display_name, max_user_id)]

    def _choose_tenant(self, session, chat_id: int, max_user_id: int, text: str):
        tenants = self.tenants.list_active()
        chosen = None
        if text.isdigit():
            idx = int(text) - 1
            if 0 <= idx < len(tenants):
                chosen = tenants[idx]
        if chosen is None:
            chosen = self.tenants.get_by_slug(text)
        if chosen is None:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Отправьте номер или идентификатор исполнителя услуги."}]
        self.customers.upsert(tenant_id=chosen.id, max_user_id=max_user_id)
        self.sessions.upsert(
            chat_id=chat_id,
            max_user_id=max_user_id,
            current_tenant_id=chosen.id,
            current_step=sm.MENU,
            context={"tenant_slug": chosen.slug},
        )
        self.db.commit()
        return [self._menu_message(chat_id, chosen.display_name, max_user_id, welcome=True)]

    def _choose_service(self, session, tenant, chat_id: int, text: str, ctx: dict[str, Any], user_id: int | None = None):
        uid = user_id or ctx.get("max_user_id")
        service_ids = [uuid.UUID(s) for s in ctx.get("services", [])]
        if not text.isdigit():
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": uid, "text": "Отправьте номер услуги."}]
        idx = int(text) - 1
        if idx < 0 or idx >= len(service_ids):
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": uid, "text": "Неверный номер услуги."}]
        service = self.catalog.get_service(tenant.id, service_ids[idx])
        if service is None:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": uid, "text": "Услуга не найдена. /start"}]
        linked_masters = self.catalog.list_service_masters(tenant.id, service.id, bookable_only=False)
        if linked_masters:
            masters = self.catalog.list_service_masters(tenant.id, service.id, bookable_only=True)
            if not masters:
                member = self.members.get_by_tenant_user(tenant.id, uid)
                role = member.role if member else ctx.get("role", "client")
                self.sessions.upsert(chat_id=chat_id, max_user_id=uid, current_tenant_id=tenant.id, current_step=sm.MENU, context={"role": role, "tenant_slug": tenant.slug, "max_user_id": uid})
                self.db.commit()
                return [{"chat_id": chat_id, "user_id": uid, "text": "У этой услуги есть специалисты, но сейчас у них нет настроенного рабочего расписания. Свяжитесь с исполнителем услуги или выберите другую услугу.", "attachments": [self._kb([[("Меню", "/menu")]])]}]
        else:
            masters = self.catalog.list_bookable_masters(tenant.id)
        ctx["service_id"] = str(service.id)
        ctx["service_name"] = service.name
        ctx["price_snapshot"] = str(service.price)
        ctx["duration_snapshot"] = service.duration_minutes
        ctx["buffer_minutes"] = service.buffer_minutes or 0
        ctx["masters"] = [str(m.id) for m in masters]
        session.current_step = sm.CHOOSE_MASTER
        session.context = ctx
        self.db.add(session)
        self.db.commit()
        if not masters:
            member = self.members.get_by_tenant_user(tenant.id, uid)
            role = member.role if member else ctx.get("role", "client")
            self.sessions.upsert(chat_id=chat_id, max_user_id=uid, current_tenant_id=tenant.id, current_step=sm.MENU, context={"role": role, "tenant_slug": tenant.slug, "max_user_id": uid})
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": uid, "text": "Сейчас нет специалистов с настроенным расписанием. Попробуйте позже или свяжитесь с исполнителем услуги.", "attachments": [self._kb([[("Меню", "/menu")]])]}]
        rows = []
        for i, m in enumerate(masters, start=1):
            rows.append([(m.display_name[:60], str(i))])
        if len(masters) > 1:
            rows.append([("Любой специалист", str(len(masters) + 1))])
        rows.append([("Назад", "back:service"), ("Меню", "/menu")])
        return [{"chat_id": chat_id, "user_id": uid, "text": "Выберите специалиста:", "attachments": [self._kb(rows)]}]

    def _booking_services_keyboard(self, tenant):
        services = self.catalog.list_active_services(tenant.id)
        rows=[]
        for i, svc in enumerate(services, start=1):
            label = f"{svc.name} — {svc.price}₽, {svc.duration_minutes} мин"
            rows.append([(label[:60], str(i))])
        rows.append([("Меню","/menu")])
        return rows, [str(s.id) for s in services]

    def _choose_master(self, session, tenant, chat_id: int, text: str, ctx: dict[str, Any], user_id: int | None = None):
        uid = user_id or ctx.get("max_user_id")
        masters = [uuid.UUID(m) for m in ctx.get("masters", [])]
        if text in {"back:service", "back"}:
            rows, svc_ids = self._booking_services_keyboard(tenant)
            ctx2 = {"tenant_slug": tenant.slug, "services": svc_ids, "role": ctx.get("role","client"), "admin_created": bool(ctx.get("admin_created")), "max_user_id": uid}
            session.current_step = sm.CHOOSE_SERVICE
            session.context = ctx2
            self.db.add(session); self.db.commit()
            is_owner = bool(self.members.get_by_tenant_user(tenant.id, uid) and self.members.get_by_tenant_user(tenant.id, uid).role == "owner")
            return [{"chat_id": chat_id, "user_id": uid, "text": "Выберите услугу для клиента:" if is_owner else "Выберите услугу:", "attachments":[self._kb(rows)]}]
        if text == "/menu":
            member = self.members.get_by_tenant_user(tenant.id, uid)
            role = member.role if member else ctx.get("role","client")
            self.sessions.upsert(chat_id=chat_id, max_user_id=uid, current_tenant_id=tenant.id, current_step=sm.MENU, context={"tenant_slug": tenant.slug, "role": role})
            self.db.commit()
            return [self._menu_message(chat_id, tenant.display_name, uid, is_owner=role=="owner")]
        if not text.isdigit():
            self.db.commit()
            rows = []
            active = self.catalog.list_active_masters(tenant.id)
            for i, mid in enumerate(masters, start=1):
                m = next((x for x in active if x.id == mid), None)
                rows.append([(m.display_name[:60] if m else "Специалист", str(i))])
            if len(masters) > 1:
                rows.append([("Любой специалист", str(len(masters)+1))])
            rows.append([("Назад", "back:service"), ("Меню", "/menu")])
            return [{"chat_id": chat_id, "user_id": uid, "text": "Выберите специалиста кнопкой:", "attachments": [self._kb(rows)]}]
        idx = int(text) - 1
        if len(masters) > 1 and idx == len(masters):
            ctx["master_id"] = None
            ctx["master_name"] = "Любой специалист"
        elif 0 <= idx < len(masters):
            active = self.catalog.list_active_masters(tenant.id)
            master = next((m for m in active if m.id == masters[idx]), None)
            ctx["master_id"] = str(masters[idx])
            ctx["master_name"] = master.display_name if master else "Специалист"
        else:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": uid, "text": "Неверный номер специалиста."}]
        session.current_step = sm.ENTER_DATE
        session.context = ctx
        self.db.add(session)
        self.db.commit()
        if tenant.booking_mode == "online_booking" and not ctx.get("master_id"):
            return [{
                "chat_id": chat_id, "user_id": uid,
                "text": "Для online_booking выберите конкретного специалиста.",
            }]
        date_rows = self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx)
        if date_rows and date_rows[-1] == [("Другая дата", "date:manual")]:
            date_rows = date_rows[:-1] + [ [("Другая дата", "date:manual")], [("Назад","back:master"),("Меню","/menu")] ]
        else:
            date_rows = date_rows + [[("Назад","back:master"),("Меню","/menu")]]
        return [{"chat_id": chat_id, "user_id": uid, "text": "Выберите дату:", "attachments": [self._kb(date_rows)]}]

    def _show_slots(self, session, tenant, chat_id: int, ctx: dict, user_id: int | None = None):
        from datetime import date as date_type

        from app.services.scheduling.slots import get_available_slots

        uid = user_id or ctx.get("max_user_id")
        master_id = uuid.UUID(ctx["master_id"]) if ctx.get("master_id") else None
        if master_id is None:
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": uid,
                "text": "Для online_booking выберите конкретного специалиста.",
            }]
        service = self.catalog.get_service(tenant.id, uuid.UUID(ctx["service_id"]))
        if service is None:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": uid, "text": "Услуга не найдена. /start"}]
        try:
            pref_day = date_type.fromisoformat(ctx["preferred_date"])
        except Exception:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": uid, "text": "Неверная дата."}]
        slots = get_available_slots(
            db=self.db,
            tenant_id=tenant.id,
            master_id=master_id,
            service_duration_minutes=service.duration_minutes,
            buffer_minutes=service.buffer_minutes or 0,
            tenant_tz=tenant.timezone,
            days_ahead=1,
            limit=200,
            start_date=pref_day,
        )
        tz = __import__("zoneinfo").ZoneInfo(tenant.timezone)
        slots = [s for s in slots if s.start.astimezone(tz).date() == pref_day]
        if not slots:
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": uid,
                "text": "Нет свободных слотов на эту дату. Выберите другую дату:",
                "attachments": [self._kb(self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx))],
            }]
        ctx["slots"] = [s.start.isoformat() for s in slots]
        session.current_step = sm.CHOOSE_SLOT
        session.context = ctx
        self.db.add(session)
        self.db.commit()
        rows = []
        row = []
        for i, sl in enumerate(slots, start=1):
            local = sl.start.astimezone(tz)
            label = local.strftime('%H:%M')
            row.append((label, str(i)))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([("Другая дата", "date:back")])
        return [{
            "chat_id": chat_id, "user_id": uid,
            "text": f"Выберите время на {pref_day.strftime('%d.%m.%Y')}:",
            "attachments": [self._kb(rows)],
        }]
    def _choose_slot(self, session, tenant, chat_id: int, max_user_id: int, text: str, ctx: dict):
        if text == "date:back":
            session.current_step = sm.ENTER_DATE
            session.context = ctx
            self.db.add(session)
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "Выберите дату:",
                "attachments": [self._kb(self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx))],
            }]
        slots = ctx.get("slots") or []
        if not text.isdigit():
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "Выберите время кнопкой.",
                "attachments": [self._kb(self._slot_rows_from_ctx(ctx, tenant))],
            }]
        idx = int(text) - 1
        if idx < 0 or idx >= len(slots):
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "Неверный слот. Выберите кнопку.",
                "attachments": [self._kb(self._slot_rows_from_ctx(ctx, tenant))],
            }]
        ctx["slot_start"] = slots[idx]
        tz = __import__('zoneinfo').ZoneInfo(tenant.timezone)
        local_dt = __import__('datetime').datetime.fromisoformat(slots[idx])
        local = local_dt.astimezone(tz)
        ctx["preferred_time_range"] = local.strftime("%H:%M")
        ctx["slot_start_local"] = local.strftime("%H:%M")
        session.current_step = sm.ENTER_NAME
        session.context = ctx
        self.db.add(session)
        self.db.commit()
        return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Как вас зовут?"}]
    def _confirm_message(self, chat_id: int, ctx: dict[str, Any], user_id: int | None = None) -> dict[str, Any]:
        text = (
            "Проверьте заявку:\n"
            f"Услуга: {ctx.get('service_name')}\n"
            f"Специалист: {ctx.get('master_name')}\n"
            f"Дата: {ctx.get('preferred_date')}\n"
            f"Время: {ctx.get('preferred_time_range')}\n"
            f"Имя: {ctx.get('customer_name')}\n"
            f"Телефон: {mask_phone(ctx.get('customer_phone'))}"
        )
        msg: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "attachments": [self._kb([[("Подтвердить", "1"), ("Отмена", "2")]])],
        }
        if user_id is not None:
            msg["user_id"] = user_id
        return msg

    def _master_window_available(self, tenant, master_id: uuid.UUID, window_start, window_end) -> bool:
        from zoneinfo import ZoneInfo
        from datetime import datetime as dt
        tz = ZoneInfo(getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow")
        start = window_start.astimezone(tz)
        end = window_end.astimezone(tz)
        if start.date() != end.date():
            return False
        day = start.date()
        weekday = day.weekday()
        wh_rows = self.schedule.list_working_hours(tenant.id, master_id, weekday)
        windows: list[tuple] = []
        if wh_rows:
            windows = [(r.start_time, r.end_time) for r in wh_rows]
        else:
            if self.schedule.has_schedule_configured(tenant.id, master_id):
                return False
            windows = [(dt.strptime("10:00","%H:%M").time(), dt.strptime("18:00","%H:%M").time())]
        inside = any(start.timetz().replace(tzinfo=None) >= ws and end.timetz().replace(tzinfo=None) <= we for ws, we in windows) if False else False
        inside = any(start.time() >= ws and end.time() <= we for ws, we in windows)
        if not inside:
            return False
        exceptions = self.schedule.list_exceptions(tenant.id, master_id, day)
        for e in exceptions:
            if e.type == "day_off":
                return False
            if e.type in {"blocked", "break", "exception"}:
                b_start = dt.combine(day, e.start_time, tzinfo=tz)
                b_end = dt.combine(day, e.end_time, tzinfo=tz)
                if start < b_end and b_start < end:
                    return False
        return True

    def _booking_window(self, tenant, ctx: dict):
        from datetime import datetime as dt, timedelta
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow")
        dur = int(ctx.get("duration_snapshot") or 0)
        buf = int(ctx.get("buffer_minutes") or 0)
        if dur <= 0:
            return None, None
        if ctx.get("slot_start"):
            try:
                start = dt.fromisoformat(ctx["slot_start"])
            except Exception:
                return None, None
            return start, start + timedelta(minutes=dur + buf)

        pref_date = str(ctx.get("preferred_date") or "").strip()
        pref_time = str(ctx.get("preferred_time_range") or ctx.get("slot_start_local") or "").strip()
        if not pref_date or not pref_time:
            return None, None
        start_str = pref_time.split("-")[0].strip()
        try:
            start_naive = dt.strptime(f"{pref_date} {start_str}", "%Y-%m-%d %H:%M")
        except Exception:
            return None, None
        start = start_naive.replace(tzinfo=tz)
        end_str = pref_time.split("-")[1].strip() if "-" in pref_time else None
        if end_str:
            try:
                end_naive = dt.strptime(f"{pref_date} {end_str}", "%Y-%m-%d %H:%M")
                end = end_naive.replace(tzinfo=tz)
                if end <= start:
                    end = start + timedelta(minutes=dur + buf)
                else:
                    end = end + timedelta(minutes=buf)
                return start, end
            except Exception:
                pass
        return start, start + timedelta(minutes=dur + buf)

    def _create_booking(self, session, tenant, chat_id: int, max_user_id: int, ctx: dict):
        phone = str(ctx.get("customer_phone") or "")
        slot_start = None
        slot_end = None
        service_end_at = None
        booking_mode = tenant.booking_mode
        admin_created = bool(ctx.get("admin_created"))
        status = "confirmed" if admin_created else "awaiting_salon"
        expires_at = None
        dur = int(ctx.get("duration_snapshot") or 0)
        buf = int(ctx.get("buffer_minutes") or 0)
        if booking_mode == "online_booking" and ctx.get("slot_start"):
            from datetime import datetime as dt
            from datetime import timedelta

            slot_start = dt.fromisoformat(ctx["slot_start"])
            service_end_at = slot_start + timedelta(minutes=dur) if dur else None
            slot_end = slot_start + timedelta(minutes=dur + buf) if dur else None
            if not admin_created:
                if getattr(tenant, "online_booking_auto_confirm", True):
                    status = "confirmed"
                else:
                    status = "pending_confirmation"
                    hold = int(getattr(tenant, "online_booking_hold_minutes", 15) or 15)
                    expires_at = datetime.now(UTC) + timedelta(minutes=max(hold, 1))
        elif booking_mode == "request_only" and not admin_created:
            from datetime import timedelta
            expires_at = datetime.now(UTC) + timedelta(hours=24)

        window_start, window_end = self._booking_window(tenant, ctx)
        if booking_mode == "request_only" and window_start and dur:
            from datetime import timedelta
            service_end_at = window_start + timedelta(minutes=dur)
        if ctx.get("master_id") and window_start and window_end:
            master_uuid = uuid.UUID(ctx["master_id"])
            self.bookings.lock_master(tenant.id, master_uuid)
            conflict = self.bookings.has_conflicting_booking(
                tenant_id=tenant.id,
                master_id=master_uuid,
                slot_start=window_start,
                slot_end=window_end,
            )
            if conflict:
                session.current_step = sm.ENTER_DATE
                session.context = ctx
                self.db.add(session)
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Это время уже занято у выбранного специалиста (учитывается длительность услуги). Выберите другую дату/время.",
                    "attachments": [self._kb(self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx))],
                }]
            if not self._master_window_available(tenant, master_uuid, window_start, window_end):
                session.current_step = sm.ENTER_DATE
                session.context = ctx
                self.db.add(session)
                self.db.commit()
                return [{
                    "chat_id": chat_id, "user_id": max_user_id,
                    "text": "Выбранное время недоступно: специалист не работает или у него закрыто это время. Выберите другую дату/время.",
                    "attachments": [self._kb(self._date_rows(getattr(tenant, "timezone", "Europe/Moscow"), 7, tenant=tenant, ctx=ctx))],
                }]
            if booking_mode == "request_only":
                slot_start, slot_end = window_start, window_end

        booking = Booking(
            tenant_id=tenant.id,
            max_user_id=max_user_id,
            chat_id=chat_id,
            service_id=uuid.UUID(ctx["service_id"]),
            master_id=uuid.UUID(ctx["master_id"]) if ctx.get("master_id") else None,
            slot_start=slot_start,
            slot_end=slot_end,
            service_end_at=service_end_at,
            preferred_date=ctx.get("preferred_date"),
            preferred_time_range=ctx.get("preferred_time_range") or ctx.get("slot_start_local"),
            status=status,
            booking_mode=booking_mode,
            price_snapshot=ctx.get("price_snapshot"),
            duration_snapshot=ctx.get("duration_snapshot"),
            buffer_minutes_snapshot=int(ctx.get("buffer_minutes") or 0),
            customer_name_snapshot=ctx.get("customer_name"),
            customer_phone_encrypted=encrypt_value(phone),
            expires_at=expires_at,
        )
        try:
            self.bookings.create(booking)
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            session.current_step = sm.ENTER_DATE
            session.context = ctx
            self.db.add(session)
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "Этот слот уже занят. Выберите другую дату/время.",
            }]
        except Exception:
            self.db.rollback()
            logger.exception("Booking creation failed for tenant=%s", tenant.id)
            session.current_step = sm.ENTER_DATE
            session.context = ctx
            self.db.add(session)
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": (
                    "Не удалось создать заявку. "
                    "Попробуйте ещё раз или выберите другое время."
                ),
                "attachments": [self._kb([[("Меню", "/menu")]])],
            }]
        self.customers.upsert(
            tenant_id=tenant.id,
            max_user_id=max_user_id,
            display_name=ctx.get("customer_name"),
            phone_encrypted=encrypt_value(phone),
        )
        session.current_step = sm.MENU
        session.context = {"tenant_slug": tenant.slug, "last_booking_id": str(booking.id), "role": ctx.get("role")}
        self.db.add(session)

        owner_msgs = [] if ctx.get("admin_created") else self._notify_owners(tenant.id, booking, ctx)
        self.db.commit()

        when = f"{ctx.get('preferred_date')} {ctx.get('preferred_time_range') or ''}".strip()
        if ctx.get("admin_created"):
            client_text = (
                f"Клиент записан.\n"
                f"Услуга: {ctx.get('service_name')}\n"
                f"Специалист: {ctx.get('master_name')}\n"
                f"Дата/время: {when}\n"
                f"Клиент: {ctx.get('customer_name')} {mask_phone(ctx.get('customer_phone'))}"
            )
        elif booking.status == "confirmed":
            client_text = f"Запись подтверждена. Время: {when}"
        elif booking.status == "pending_confirmation":
            client_text = (
                f"Запись зарезервирована на {when}. "
                "Ожидает подтверждения исполнителя услуги."
            )
        else:
            client_text = "Заявка создана. Статус: ожидает подтверждения исполнителя услуги."
        client_msg = {"chat_id": chat_id, "user_id": max_user_id, "text": client_text}
        member = self.members.get_by_tenant_user(tenant.id, max_user_id)
        is_owner = bool(member and member.role == "owner")
        menu_msg = self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=is_owner)
        return [client_msg, *owner_msgs, menu_msg]

    def _notify_owners(self, tenant_id: uuid.UUID, booking: Booking, ctx: dict):
        owners = self.members.list_active_owners(tenant_id)
        msgs: list[dict[str, Any]] = []
        for owner in owners:
            text = (
                f"Новая заявка\n"
                f"Услуга: {ctx.get('service_name')}\n"
                f"Специалист: {ctx.get('master_name')}\n"
                f"Дата: {ctx.get('preferred_date')}\n"
                f"Время: {ctx.get('preferred_time_range')}\n"
                f"Клиент: {ctx.get('customer_name')} {mask_phone(ctx.get('customer_phone'))}\n"
                f"Статус: {self._status_label(booking.status)}"
            )
            attachments = [self._kb([[
                ("Подтвердить", f"owner:confirm:{booking.id}"),
                ("Отклонить", f"owner:reject:{booking.id}"),
            ]])]
            payload = {"text": text, "user_id": owner.max_user_id, "attachments": attachments}
            self.outbox.enqueue(
                tenant_id=tenant_id,
                chat_id=owner.max_user_id,
                payload=payload,
                dedupe_key=f"booking:{booking.id}:owner_notify:{owner.max_user_id}",
            )
            msgs.append({"chat_id": owner.max_user_id, "user_id": owner.max_user_id, "text": text, "attachments": attachments, "queued": True})
        return msgs

    def _handle_owner_action(self, chat_id: int, max_user_id: int, text: str):
        # Text commands for backward compatibility
        parts = text.split()
        if len(parts) == 2 and parts[0] in {"/confirm", "/reject"}:
            cmd = "owner:confirm" if parts[0] == "/confirm" else "owner:reject"
            return self._owner_change_booking_status(chat_id, max_user_id, cmd, parts[1])

        if text in {"client:bookings"}:
            tenant = self._resolve_tenant(self.sessions.get(chat_id)) or self.tenants.get_by_slug((self.sessions.get(chat_id).context or {}).get("tenant_slug")) if self.sessions.get(chat_id) else None
            if tenant is None:
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Сессия устарела. /start"}]
            return self._client_bookings(chat_id, max_user_id, tenant)
        if text.startswith("client:cancel:") and not text.startswith("client:cancel_confirm:"):
            return self._client_cancel_prompt(chat_id, max_user_id, text.split(":", 2)[2])
        if text.startswith("client:cancel_confirm:"):
            return self._client_cancel_confirm(chat_id, max_user_id, text.split(":", 2)[2])
        if text == "owner:bookings":
            return self._owner_bookings_dates(chat_id, max_user_id)
        if text == "owner:copy_link":
            tenant = self._owner_tenant(max_user_id)
            if tenant is None:
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Вы не привязаны как владелец исполнителя услуги."}]
            link = self._tenant_client_link(tenant)
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": f"Ссылка для клиентов «{tenant.display_name}»:\n{link}\n\nНажмите и удерживайте ссылку, чтобы скопировать.",
                "attachments": [self._kb([[("Меню", "/menu")]])],
            }]
        if text == "owner:instruction":
            tenant = self._owner_tenant(max_user_id)
            if tenant is None:
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Вы не привязаны как владелец исполнителя услуги."}]
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": self._owner_onboarding_text(tenant.display_name), "attachments": [self._kb([[("Услуги и специалисты","owner:catalog")],[("Меню","/menu")]])]}]
        if text == "owner:readiness":
            tenant = self._owner_tenant(max_user_id)
            if tenant is None:
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Вы не привязаны как владелец исполнителя услуги."}]
            return [self._owner_readiness_message(chat_id, max_user_id, tenant)]
        if text == "owner:catalog":
            tenant = self._owner_tenant(max_user_id)
            if tenant is None:
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Вы не привязаны как владелец исполнителя услуги."}]
            return self._owner_catalog_menu(chat_id, max_user_id, tenant)
        if text.startswith("owner:bookings:"):
            day = text.split(":", 2)[2]
            return self._owner_bookings_for_day(chat_id, max_user_id, day)
        if text.startswith("owner:assign:"):
            parts = text.split(":", 3)
            if len(parts) == 4:
                return self._owner_assign_and_confirm(chat_id, max_user_id, parts[2], parts[3])
        if any(text.startswith(pfx) for pfx in ("owner:confirm:", "owner:reject:", "owner:cancel:", "owner:cancel_confirm:", "owner:complete:", "owner:no_show:")):
            parts = text.split(":", 2)
            cmd = f"owner:{parts[1]}"
            return self._owner_change_booking_status(chat_id, max_user_id, cmd, parts[2])
        # Plain YYYY-MM-DD from owner - convenient manual date lookup,
        # but not when owner is in booking/catalog/schedule flow (date buttons send same format).
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            session = self.sessions.get(chat_id)
            step = (session.current_step if session else None) or sm.START
            booking_steps = {
                sm.CHOOSE_TENANT, sm.CHOOSE_SERVICE, sm.CHOOSE_MASTER,
                sm.ENTER_DATE, sm.CHOOSE_SLOT, sm.ENTER_TIME,
                sm.ENTER_NAME, sm.ENTER_PHONE, sm.CONFIRM,
            }
            if step not in booking_steps and not str(step).startswith("owner_"):
                tenant = self._owner_tenant(max_user_id)
                if tenant is not None:
                    try:
                        from datetime import datetime as dt
                        dt.strptime(text, "%Y-%m-%d")
                        return self._owner_bookings_for_day(chat_id, max_user_id, text)
                    except Exception:
                        pass
        return None

    def _owner_tenant(self, max_user_id: int):
        # Resolve owner tenant from latest active owner membership
        members = self.members.list_for_user(max_user_id)
        owners = [m for m in members if m.role == "owner" and m.is_active]
        if not owners:
            return None
        tenant = self.tenants.get_by_id(owners[0].tenant_id)
        if tenant and tenant.status == "active":
            return tenant
        return None

    def _owner_bookings_dates(self, chat_id: int, max_user_id: int):
        tenant = self._owner_tenant(max_user_id)
        if tenant is None:
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Вы не привязаны как владелец исполнителя услуги."}]
        from datetime import datetime as dt, timedelta
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow")
        today = datetime.now(tz).date()
        remapped: list[list[tuple[str, str]]] = []
        weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        for i in range(14):
            d = today + timedelta(days=i)
            bookings = self.bookings.list_for_tenant_day(tenant.id, d, tz)
            if not bookings:
                continue
            label = f"{d.strftime('%d.%m')} ({weekdays[d.weekday()]})"
            if i == 0:
                label = f"Сегодня {label}"
            elif i == 1:
                label = f"Завтра {label}"
            label = f"{label} · {len(bookings)}"
            remapped.append([(label, f"owner:bookings:{d.isoformat()}")])
        remapped.append([("Ввести дату", "owner:bookings:manual"), ("Меню", "/menu")])
        if len(remapped) == 1:
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "На ближайшие 14 дней заявок нет. Можно ввести дату вручную.",
                "attachments": [self._kb(remapped)],
            }]
        return [{
            "chat_id": chat_id, "user_id": max_user_id,
            "text": "Выберите дату с заявками:",
            "attachments": [self._kb(remapped)],
        }]

    def _owner_bookings_for_day(self, chat_id: int, max_user_id: int, day_raw: str):
        tenant = self._owner_tenant(max_user_id)
        if tenant is None:
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Вы не привязаны как владелец исполнителя услуги."}]
        if day_raw == "manual":
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Введите дату в формате YYYY-MM-DD (например 2026-12-01)."}]
        try:
            from datetime import datetime as dt
            from zoneinfo import ZoneInfo
            day = dt.strptime(day_raw, "%Y-%m-%d").date()
        except Exception:
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Неверная дата. Используйте YYYY-MM-DD."}]
        tz = ZoneInfo(getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow")
        bookings = self.bookings.list_for_tenant_day(tenant.id, day, tz)
        if not bookings:
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": f"На {day.strftime('%d.%m.%Y')} заявок нет.",
                "attachments": [self._kb([[("Другие даты", "owner:bookings")]])],
            }]
        msgs: list[dict[str, Any]] = [{
            "chat_id": chat_id, "user_id": max_user_id,
            "text": f"Заявки на {day.strftime('%d.%m.%Y')}:",
        }]
        for b in bookings[:20]:
            svc = self.catalog.get_service(tenant.id, b.service_id)
            master_name = None
            if b.master_id:
                m = self.catalog.get_master(tenant.id, b.master_id)
                master_name = m.display_name if m else None
            time_str = b.preferred_time_range or (b.slot_start.astimezone(tz).strftime('%H:%M') if b.slot_start else '-')
            text = (
                f"{time_str} — {svc.name if svc else 'Услуга'}\n"
                f"Специалист: {master_name or '-'}\n"
                f"Клиент: {b.customer_name_snapshot or '-'} {mask_phone('') if not b.customer_phone_encrypted else ''}\n"
                f"Статус: {self._status_label(b.status)}"
            ).strip()
            # avoid empty masked placeholder; mask stored phone properly
            if b.customer_phone_encrypted:
                try:
                    from app.core.crypto import decrypt_value
                    text = text.replace("Клиент: " + (b.customer_name_snapshot or '-'), f"Клиент: {b.customer_name_snapshot or '-'} {mask_phone(decrypt_value(b.customer_phone_encrypted))}")
                except Exception:
                    pass
            attachments = []
            if b.status in {"awaiting_salon", "pending_confirmation"}:
                attachments = [self._kb([[
                    ("Подтвердить", f"owner:confirm:{b.id}"),
                    ("Отклонить", f"owner:reject:{b.id}"),
                ], [("Отменить", f"owner:cancel:{b.id}")]])]
            elif b.status == "confirmed":
                attachments = [self._kb([[("Завершена", f"owner:complete:{b.id}"), ("Не пришёл", f"owner:no_show:{b.id}")], [("Отменить", f"owner:cancel:{b.id}")]])]
            msg = {"chat_id": chat_id, "user_id": max_user_id, "text": text}
            if attachments:
                msg["attachments"] = attachments
            msgs.append(msg)
        msgs.append({
            "chat_id": chat_id, "user_id": max_user_id,
            "text": "Выберите действие:",
            "attachments": [self._kb([[("Другие даты", "owner:bookings"), ("Меню", "/menu")]])],
        })
        return msgs

    def _booking_summary(self, booking, tenant, *, include_client=False) -> str:
        svc = self.catalog.get_service(booking.tenant_id, booking.service_id) if booking.service_id else None
        master = self.catalog.get_master(booking.tenant_id, booking.master_id) if booking.master_id else None
        tz_name = getattr(tenant, "timezone", "Europe/Moscow") or "Europe/Moscow"
        when = booking.preferred_time_range or ""
        if booking.slot_start:
            try:
                from zoneinfo import ZoneInfo
                local = booking.slot_start.astimezone(ZoneInfo(tz_name))
                when = local.strftime("%d.%m.%Y %H:%M")
            except Exception:
                pass
        elif booking.preferred_date:
            when = f"{booking.preferred_date} {booking.preferred_time_range or ''}".strip()
        parts = [f"Статус: {self._status_label(booking.status)}"]
        if svc:
            parts.append(f"Услуга: {svc.name}")
        parts.append(f"Специалист: {master.display_name if master else '-'}")
        parts.append(f"Время: {when or '-'}")
        if include_client:
            phone = ""
            if booking.customer_phone_encrypted:
                try:
                    from app.core.crypto import decrypt_value
                    phone = mask_phone(decrypt_value(booking.customer_phone_encrypted))
                except Exception:
                    phone = ""
            parts.append(f"Клиент: {booking.customer_name_snapshot or '-'} {phone}".strip())
        return "\n".join(parts)

    def _client_bookings(self, chat_id: int, max_user_id: int, tenant):
        bookings = [b for b in self.bookings.list_for_user(tenant.id, max_user_id) if b.status in {"awaiting_salon","pending_confirmation","confirmed"}]
        if not bookings:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "У вас пока нет заявок.", "attachments": [self._kb([[("Меню","/menu")]])]}]
        msgs: list[dict[str, Any]] = [{"chat_id": chat_id, "user_id": max_user_id, "text": "Ваши заявки:"}]
        cancellable = {"awaiting_salon", "pending_confirmation", "confirmed"}
        for b in bookings[:10]:
            text = self._booking_summary(b, tenant)
            msg: dict[str, Any] = {"chat_id": chat_id, "user_id": max_user_id, "text": text}
            if b.status in cancellable:
                msg["attachments"] = [self._kb([[("Отменить заявку", f"client:cancel:{b.id}")]])]
            msgs.append(msg)
        msgs.append({"chat_id": chat_id, "user_id": max_user_id, "text": "Выберите действие:", "attachments": [self._kb([[("Меню","/menu")]])]})
        self.db.commit()
        return msgs

    def _client_cancel_prompt(self, chat_id: int, max_user_id: int, booking_id_raw: str):
        try:
            booking_id = uuid.UUID(booking_id_raw)
        except Exception:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Некорректная заявка.", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]
        booking = self.bookings.get_by_id(booking_id)
        if booking is None or booking.max_user_id != max_user_id:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка не найдена.", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]
        tenant = self.tenants.get_by_id(booking.tenant_id)
        if tenant is None:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка не найдена.", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]
        if booking.status not in {"awaiting_salon","pending_confirmation","confirmed"}:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": f"Заявку нельзя отменить: {self._status_label(booking.status)}", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]
        self.db.commit()
        return [{
            "chat_id": chat_id, "user_id": max_user_id,
            "text": "Отменить эту заявку?\n\n" + self._booking_summary(booking, tenant),
            "attachments": [self._kb([[("Да, отменить", f"client:cancel_confirm:{booking.id}")],[("Нет", "client:bookings")]])],
        }]

    def _client_cancel_confirm(self, chat_id: int, max_user_id: int, booking_id_raw: str):
        try:
            booking_id = uuid.UUID(booking_id_raw)
        except Exception:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Некорректная заявка.", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]
        booking = self.bookings.get_by_id(booking_id)
        if booking is None or booking.max_user_id != max_user_id:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка не найдена.", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]
        tenant = self.tenants.get_by_id(booking.tenant_id)
        if tenant is None:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка не найдена.", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]

        updated = self.bookings.transition_status(
            tenant_id=booking.tenant_id,
            booking_id=booking.id,
            from_status=["awaiting_salon", "pending_confirmation", "confirmed"],
            to_status="cancelled",
        )
        if updated is None:
            self.db.refresh(booking)
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": f"Заявка уже обработана: {self._status_label(booking.status)}", "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]}]
        booking = updated

        owner_msgs: list[dict[str, Any]] = []
        summary = self._booking_summary(booking, tenant, include_client=True)
        for owner in self.members.list_active_owners(booking.tenant_id):
            payload = {"user_id": owner.max_user_id, "text": f"Клиент отменил заявку\n\n{summary}", "attachments": [self._kb([[("Все заявки","owner:bookings"),("Меню","/menu")]])]}
            self.outbox.enqueue(tenant_id=booking.tenant_id, chat_id=owner.max_user_id, payload=payload, dedupe_key=f"booking:{booking.id}:cancelled_by_client:{owner.max_user_id}")
            owner_msgs.append({"chat_id": owner.max_user_id, "user_id": owner.max_user_id, **payload, "queued": True})
        self.db.commit()
        return [
            {"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка отменена.\n\n" + self._booking_summary(booking, tenant), "attachments": [self._kb([[("Мои заявки","client:bookings"),("Меню","/menu")]])]},
            *owner_msgs,
        ]

    def _owner_assign_and_confirm(self, chat_id: int, max_user_id: int, booking_id_raw: str, master_id_raw: str):
        try:
            booking_id = uuid.UUID(booking_id_raw)
            master_id = uuid.UUID(master_id_raw)
        except ValueError:
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Некорректные данные."}]
        booking = self.bookings.get_by_id(booking_id)
        if booking is None:
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка не найдена."}]
        member = self.members.get_by_tenant_user(booking.tenant_id, max_user_id)
        if member is None or member.role != "owner":
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Недостаточно прав."}]
        tenant = self.tenants.get_by_id(booking.tenant_id)
        if booking.status not in {"awaiting_salon", "pending_confirmation"}:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": f"Заявка уже обработана: {self._status_label(booking.status)}"}]
        master = self.catalog.get_master(booking.tenant_id, master_id)
        if master is None:
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Специалист не найден."}]
        # compute busy window for unassigned request-only bookings
        slot_start, slot_end, service_end_at = booking.slot_start, booking.slot_end, booking.service_end_at
        if (slot_start is None or slot_end is None) and booking.preferred_date and booking.preferred_time_range and booking.duration_snapshot:
            ctx = {
                "preferred_date": booking.preferred_date,
                "preferred_time_range": booking.preferred_time_range,
                "duration_snapshot": booking.duration_snapshot,
                "buffer_minutes": booking.buffer_minutes_snapshot or 0,
            }
            slot_start, slot_end = self._booking_window(tenant, ctx)
            if slot_start and booking.duration_snapshot:
                from datetime import timedelta
                service_end_at = slot_start + timedelta(minutes=int(booking.duration_snapshot))
        if slot_start and slot_end:
            conflict = self.bookings.has_conflicting_booking(tenant_id=booking.tenant_id, master_id=master_id, slot_start=slot_start, slot_end=slot_end, exclude_booking_id=booking.id)
            if conflict:
                self.db.commit()
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Нельзя подтвердить: у выбранного специалиста конфликтующая запись.", "attachments": [self._kb([[("Все заявки","owner:bookings"),("Меню","/menu")]])]}]
        booking.master_id = master_id
        if slot_start: booking.slot_start = slot_start
        if slot_end: booking.slot_end = slot_end
        if service_end_at: booking.service_end_at = service_end_at
        self.db.add(booking)
        self.db.flush()
        return self._owner_change_booking_status(chat_id, max_user_id, "owner:confirm", booking_id_raw)

    def _owner_change_booking_status(self, chat_id: int, max_user_id: int, cmd: str, booking_id_raw: str):
        try:
            booking_id = uuid.UUID(booking_id_raw)
        except ValueError:
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Некорректный ID заявки."}]

        booking = self.bookings.get_by_id(booking_id)
        if booking is None:
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Заявка не найдена."}]

        member = self.members.get_by_tenant_user(booking.tenant_id, max_user_id)
        if member is None or member.role != "owner":
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Недостаточно прав."}]

        tenant = self.tenants.get_by_id(booking.tenant_id)
        if cmd == "owner:cancel":
            if booking.status not in {"awaiting_salon", "pending_confirmation", "confirmed"}:
                self.db.commit()
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": f"Заявку нельзя отменить: {self._status_label(booking.status)}", "attachments": [self._kb([[("Все заявки","owner:bookings"),("Меню","/menu")]])]}]
            back_day = booking.preferred_date or (booking.slot_start.astimezone(__import__("zoneinfo").ZoneInfo(getattr(tenant,"timezone","Europe/Moscow") or "Europe/Moscow")).strftime("%Y-%m-%d") if booking.slot_start and tenant else "")
            back_payload = f"owner:bookings:{back_day}" if back_day else "owner:bookings"
            self.db.commit()
            return [{
                "chat_id": chat_id, "user_id": max_user_id,
                "text": "Отменить эту заявку?\n\n" + self._booking_summary(booking, tenant, include_client=True),
                "attachments": [self._kb([[("Да, отменить", f"owner:cancel_confirm:{booking.id}")],[("Нет", back_payload)]])],
            }]

        if cmd == "owner:cancel_confirm":
            from_statuses = ["awaiting_salon", "pending_confirmation", "confirmed"]
            new_status = "cancelled"
        elif cmd == "owner:confirm":
            if booking.master_id is None:
                # require assigning master before confirm for any-specialist requests
                masters = self.catalog.list_masters(tenant.id) if tenant else []
                if not masters:
                    self.db.commit()
                    return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Нельзя подтвердить: нет специалистов. Добавьте специалиста в разделе «Услуги и специалисты».", "attachments": [self._kb([[("Услуги и специалисты","owner:catalog"),("Меню","/menu")]])]}]
                rows=[]
                for i,m in enumerate(masters,1):
                    if i%2==1: rows.append([])
                    rows[-1].append((m.display_name, f"owner:assign:{booking.id}:{m.id}"))
                rows.append([("Назад","owner:bookings")])
                self.db.commit()
                return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Выберите специалиста для подтверждения заявки:\n\n" + self._booking_summary(booking, tenant, include_client=True), "attachments": [self._kb(rows)]}]
            # check conflict at confirm time
            if booking.slot_start and booking.slot_end:
                conflict = self.bookings.has_conflicting_booking(tenant_id=booking.tenant_id, master_id=booking.master_id, slot_start=booking.slot_start, slot_end=booking.slot_end, exclude_booking_id=booking.id)
                if conflict:
                    self.db.commit()
                    return [{"chat_id": chat_id, "user_id": max_user_id, "text": "Нельзя подтвердить: у специалиста уже есть конфликтующая запись на это время.", "attachments": [self._kb([[("Все заявки","owner:bookings"),("Меню","/menu")]])]}]
            from_statuses = ["awaiting_salon", "pending_confirmation"]
            new_status = "confirmed"
        elif cmd == "owner:complete":
            from_statuses = ["confirmed"]
            new_status = "completed"
        elif cmd == "owner:no_show":
            from_statuses = ["confirmed"]
            new_status = "no_show"
        else:
            from_statuses = ["awaiting_salon", "pending_confirmation"]
            new_status = "rejected"

        updated = self.bookings.transition_status(
            tenant_id=booking.tenant_id,
            booking_id=booking.id,
            from_status=from_statuses,
            to_status=new_status,
        )
        if updated is None:
            self.db.refresh(booking)
            self.db.commit()
            return [{"chat_id": chat_id, "user_id": max_user_id, "text": f"Заявка уже обработана: {self._status_label(booking.status)}"}]
        booking = updated

        summary = self._booking_summary(booking, tenant, include_client=False)
        if new_status == "confirmed":
            client_text = f"Ваша заявка подтверждена исполнителем услуги.\n\n{summary}"
        elif new_status == "cancelled":
            client_text = f"Ваша заявка отменена исполнителем услуги.\n\n{summary}\n\nЕсли нужно, выберите другое время."
        elif new_status == "completed":
            client_text = f"Ваша заявка отмечена как завершённая.\n\n{summary}\n\nСпасибо за визит!"
        elif new_status == "no_show":
            client_text = f"Ваша заявка отмечена как неявка.\n\n{summary}\n\nЕсли хотите записаться снова: /start"
        else:
            client_text = f"Заявка отклонена исполнителем услуги.\n\n{summary}\n\nВыберите другое время: /start."
        self.outbox.enqueue(
            tenant_id=booking.tenant_id,
            chat_id=booking.chat_id,
            payload={"user_id": booking.max_user_id, "text": client_text, "attachments": [self._kb([[("Меню","/menu")]])]},
            dedupe_key=f"booking:{booking.id}:status_notify:client:{new_status}",
        )

        owner_text = f"Статус заявки обновлён: {self._status_label(new_status)}.\n\n{self._booking_summary(booking, tenant, include_client=True)}"
        # Send menu buttons to client after status update
        client_member = self.members.get_by_tenant_user(booking.tenant_id, booking.max_user_id)
        client_is_owner = bool(client_member and client_member.role == "owner")
        client_menu = self._menu_message(booking.chat_id, tenant.display_name if tenant else "Исполнитель услуги", booking.max_user_id, is_owner=client_is_owner)
        self.outbox.enqueue(
            tenant_id=booking.tenant_id,
            chat_id=booking.chat_id,
            payload={"text": client_menu["text"], "user_id": booking.max_user_id, "attachments": client_menu.get("attachments")},
            dedupe_key=f"booking:{booking.id}:status_menu:client:{new_status}",
        )
        client_menu["queued"] = True
        self.db.commit()
        return [
            {"chat_id": chat_id, "user_id": max_user_id, "text": owner_text, "attachments": [self._kb([[("Все заявки","owner:bookings"),("Меню","/menu")]])]},
            {"chat_id": booking.chat_id, "user_id": booking.max_user_id, "text": client_text, "attachments": [self._kb([[("Меню","/menu")]])], "queued": True},
            client_menu,
        ]

    def _resolve_tenant(self, session):
        if session.current_tenant_id:
            for t in self.tenants.list_active():
                if t.id == session.current_tenant_id:
                    return t
        slug = (session.context or {}).get("tenant_slug")
        if slug:
            return self.tenants.get_by_slug(slug)
        return None

    def _handle_callback(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Contract-agnostic callback adapter.

        MAX callback contract is not fully confirmed; we only route safe text-like
        payloads through the existing text flow. Unknown callbacks are ignored.
        """
        from app.services.webhooks.normalizer import normalize_max_event

        n = normalize_max_event(payload)
        callback_id = n.get("callback_id")
        text = str(n.get("text") or "").strip()
        if not n.get("chat_id") or not n.get("user_id") or not text:
            logger.info(
                "Callback ignored (missing route data): update_type=%s callback_id=%s",
                n.get("event_type"),
                callback_id,
            )
            return []

        # Reuse message flow by presenting normalized text.
        synthetic = {
            "update_type": "message_created",
            "message": {
                "chat_id": n.get("chat_id"),
                "sender": {"user_id": n.get("user_id"), "name": n.get("sender_name")},
                "body": {"text": text},
            },
        }
        logger.info("Callback routed as text: callback_id=%s text=%s", callback_id, text[:80])
        return self._handle_message(synthetic)

    @staticmethod
    def _normalize_date(value: str) -> str | None:
        try:
            d = date.fromisoformat(value.strip())
        except ValueError:
            return None
        if d < datetime.now(UTC).date():
            return None
        return d.isoformat()

    @staticmethod
    def _normalize_time_range(value: str) -> str | None:
        raw = value.strip().replace(" ", "")
        if not raw:
            return None
        if "-" in raw:
            left, right = raw.split("-", 1)
            try:
                t1 = datetime.strptime(left, "%H:%M").time()
                t2 = datetime.strptime(right, "%H:%M").time()
            except ValueError:
                return None
            if t2 <= t1:
                return None
            return f"{t1.strftime('%H:%M')}-{t2.strftime('%H:%M')}"
        try:
            t = datetime.strptime(raw, "%H:%M").time()
        except ValueError:
            return None
        return t.strftime("%H:%M")


    # --- Owner catalog wizard ---
    def _owner_catalog_menu(self, chat_id: int, max_user_id: int, tenant):
        self.sessions.upsert(chat_id=chat_id, max_user_id=max_user_id, current_tenant_id=tenant.id, current_step=sm.OWNER_CATALOG_MENU, context={"tenant_slug": tenant.slug, "role":"owner"})
        self.db.commit()
        return [{"chat_id":chat_id,"user_id":max_user_id,"text":"Услуги и специалисты: выберите раздел.","attachments":[self._kb([
            [("Услуги","oc:services"),("Специалисты","oc:masters")],
            [("Расписание/закрытие","oc:schedule")],
            [("Меню","/menu")],
        ])]}]

    def _owner_services_list(self, chat_id, max_user_id, tenant):
        svcs = self.catalog.list_all_services(tenant.id)
        rows=[[("➕ Добавить услугу","oc:svc:add")]]
        for svc in svcs[:20]:
            mark="✅" if svc.is_active else "⛔"
            rows.append([(f"{mark} {svc.name} · {int(svc.price or 0)}₽ · {svc.duration_minutes}мин","oc:svc:edit:"+str(svc.id))])
        rows.append([("Назад","owner:catalog")])
        self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=sm.OWNER_SERVICE_LIST,context={"tenant_slug":tenant.slug,"role":"owner"})
        self.db.commit()
        return [{"chat_id":chat_id,"user_id":max_user_id,"text":"Услуги:","attachments":[self._kb(rows)]}]

    def _owner_masters_list(self, chat_id, max_user_id, tenant):
        masters = self.catalog.list_all_masters(tenant.id)
        rows=[[("➕ Добавить специалиста","oc:mst:add")]]
        for m in masters[:20]:
            mark="✅" if m.is_active else "⛔"
            rows.append([(f"{mark} {m.display_name}","oc:mst:edit:"+str(m.id))])
        rows.append([("Назад","owner:catalog")])
        self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=sm.OWNER_MASTER_LIST,context={"tenant_slug":tenant.slug,"role":"owner"})
        self.db.commit()
        return [{"chat_id":chat_id,"user_id":max_user_id,"text":"Специалисты:","attachments":[self._kb(rows)]}]

    def _owner_schedule_master_list(self, chat_id, max_user_id, tenant):
        masters = self.catalog.list_active_masters(tenant.id)
        if not masters:
            self.db.commit()
            return [{"chat_id":chat_id,"user_id":max_user_id,"text":"Сначала добавьте специалиста.","attachments":[self._kb([[("К специалистам","oc:masters")],[("Назад","owner:catalog")]])]}]
        rows=[[(m.display_name,"oc:sch:m:"+str(m.id))] for m in masters[:30]]
        rows.append([("Назад","owner:catalog")])
        self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=sm.OWNER_SCHEDULE_MASTER,context={"tenant_slug":tenant.slug,"role":"owner"})
        self.db.commit()
        return [{"chat_id":chat_id,"user_id":max_user_id,"text":"Выберите специалиста для расписания/закрытий:","attachments":[self._kb(rows)]}]

    def _owner_schedule_menu(self, chat_id, max_user_id, tenant, master_id):
        m=self.catalog.get_master(tenant.id, uuid.UUID(master_id))
        if not m: return self._owner_schedule_master_list(chat_id,max_user_id,tenant)
        ctx={"tenant_slug":tenant.slug,"role":"owner","sch_master_id":str(m.id),"sch_master_name":m.display_name}
        self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=sm.OWNER_SCHEDULE_MENU,context=ctx)
        self.db.commit()
        return [{"chat_id":chat_id,"user_id":max_user_id,"text":f"Специалист: {m.display_name}\nЧто настроить?","attachments":[self._kb([
            [("Недельный график","oc:sch:weekly"),("Посмотреть график","oc:sch:view")],
            [("Закрыть день/время","oc:sch:close")],
            [("Список закрытий","oc:sch:list")],
            [("К специалистам","oc:schedule"),("Меню","/menu")],
        ])]}]

    def _owner_catalog_set_step(self, chat_id, max_user_id, tenant, step, ctx, text, kb_rows=None):
        ctx = {**ctx, "tenant_slug": tenant.slug, "role":"owner"}
        self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=step,context=ctx)
        self.db.commit()
        msg={"chat_id":chat_id,"user_id":max_user_id,"text":text}
        if kb_rows: msg["attachments"]=[self._kb(kb_rows)]
        return [msg]

    @staticmethod
    def _parse_hhmm(text):
        try:
            return __import__("datetime").datetime.strptime((text or "").strip(), "%H:%M").time()
        except Exception:
            return None

    def _weekday_rows(self, selected):
        names=["Пн","Вт","Ср","Чт","Пт","Сб","Вс"]
        rows=[]; row=[]
        for i,n in enumerate(names):
            mark="☑" if i in set(selected) else "☐"
            row.append((f"{mark} {n}", f"oc:wd:{i}"))
            if len(row)==4: rows.append(row); row=[]
        if row: rows.append(row)
        rows.append([("Далее","oc:wd:next"),("Отмена","owner:catalog")])
        return rows

    @staticmethod
    def _schedule_time_rows(start_hhmm: str, end_hhmm: str, step_minutes: int = 30, *, back: str, manual: str):
        from datetime import datetime as dt, timedelta
        s = dt.strptime(start_hhmm, "%H:%M")
        e = dt.strptime(end_hhmm, "%H:%M")
        rows=[]; row=[]
        cur=s
        while cur <= e:
            t=cur.strftime("%H:%M")
            row.append((t,t))
            if len(row)==4:
                rows.append(row); row=[]
            cur += timedelta(minutes=step_minutes)
        if row: rows.append(row)
        rows.append([("Ввести вручную", manual), ("Назад", back)])
        return rows

    def _owner_schedule_view(self, chat_id, max_user_id, tenant, ctx):
        mid=uuid.UUID(ctx["sch_master_id"])
        hours=self.schedule.list_weekly_hours_for_master(tenant.id, mid)
        names=["Пн","Вт","Ср","Чт","Пт","Сб","Вс"]
        by_day={i:[] for i in range(7)}
        for h in hours:
            if h.is_working:
                by_day[int(h.weekday)].append(f"{h.start_time.strftime('%H:%M')}-{h.end_time.strftime('%H:%M')}")
        lines=[f"График: {ctx.get('sch_master_name','специалист')}"]
        any_work=False
        for i,n in enumerate(names):
            vals=by_day[i]
            if vals:
                any_work=True
                lines.append(f"• {n}: {', '.join(vals)}")
            else:
                lines.append(f"• {n}: выходной")
        if not any_work:
            lines.append("")
            lines.append("График пока не настроен. Используется дефолт, если настроек нет вообще.")
        self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=sm.OWNER_SCHEDULE_MENU,context=ctx)
        self.db.commit()
        return [{"chat_id":chat_id,"user_id":max_user_id,"text":"\n".join(lines),"attachments":[self._kb([[("Недельный график","oc:sch:weekly"),("Закрыть день/время","oc:sch:close")],[("Список закрытий","oc:sch:list")],[("К специалистам","oc:schedule"),("Меню","/menu")]])]}]

    def _owner_exception_list(self, chat_id, max_user_id, tenant, ctx):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz=ZoneInfo(getattr(tenant,"timezone","Europe/Moscow") or "Europe/Moscow")
        today=datetime.now(tz).date()
        exs=self.schedule.list_exceptions_for_master(tenant.id, uuid.UUID(ctx["sch_master_id"]), today, limit=15)
        rows=[]; lines=[f"Закрытия: {ctx.get('sch_master_name','специалист')}"]
        if not exs: lines.append("Нет будущих закрытий.")
        for ex in exs:
            label=f"{ex.date.isoformat()} {ex.start_time.strftime('%H:%M')}-{ex.end_time.strftime('%H:%M')}" + (" весь день" if ex.type=='day_off' else "")
            lines.append("• "+label)
            rows.append([(f"Убрать {label[:28]}","oc:ex:del:"+str(ex.id))])
        rows.append([("Назад","oc:sch:m:"+ctx["sch_master_id"])])
        self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=sm.OWNER_EXCEPTION_LIST,context=ctx)
        self.db.commit()
        return [{"chat_id":chat_id,"user_id":max_user_id,"text":"\n".join(lines[:20]),"attachments":[self._kb(rows)]}]

    def _handle_owner_catalog_step(self, session, tenant, chat_id, max_user_id, text, step, ctx):
        if tenant is None:
            self.db.commit(); return [{"chat_id":chat_id,"user_id":max_user_id,"text":"Сессия устарела. /start"}]
        if text == "/menu":
            self.sessions.upsert(chat_id=chat_id,max_user_id=max_user_id,current_tenant_id=tenant.id,current_step=sm.MENU,context={"tenant_slug":tenant.slug,"role":"owner"})
            self.db.commit(); return [self._menu_message(chat_id, tenant.display_name, max_user_id, is_owner=True)]
        if text == "owner:catalog":
            return self._owner_catalog_menu(chat_id,max_user_id,tenant)
        if step == sm.OWNER_CATALOG_MENU:
            if text == "oc:services": return self._owner_services_list(chat_id,max_user_id,tenant)
            if text == "oc:masters": return self._owner_masters_list(chat_id,max_user_id,tenant)
            if text == "oc:schedule": return self._owner_schedule_master_list(chat_id,max_user_id,tenant)
            return self._owner_catalog_menu(chat_id,max_user_id,tenant)
        if step == sm.OWNER_SERVICE_LIST:
            if text == "oc:svc:add":
                return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_NAME,{},"Введите название услуги:", [[("Отмена","oc:services")]])
            if text.startswith("oc:svc:edit:"):
                sid=text.split(":")[-1]; svc=self.catalog.get_service(tenant.id, uuid.UUID(sid))
                if not svc: return self._owner_services_list(chat_id,max_user_id,tenant)
                c={"svc_id":sid}
                return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_LIST,c,
                    f"Услуга: {svc.name}\nЦена: {int(svc.price or 0)}₽\nДлительность: {svc.duration_minutes} мин\nБуфер: {svc.buffer_minutes} мин\nСтатус: {'активна' if svc.is_active else 'скрыта'}",
                    [[("Переименовать","oc:svc:ren"),("Цена","oc:svc:price")],[("Длительность","oc:svc:dur"),("Буфер","oc:svc:buf")],[("Специалисты","oc:svc:masters"),("Вкл/Скрыть","oc:svc:toggle")],[("Назад","oc:services")]])
            if text == "oc:svc:ren" and ctx.get("svc_id"): return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_NAME,{"svc_id":ctx["svc_id"],"edit":True},"Введите новое название услуги:", [[("Отмена","oc:services")]])
            if text == "oc:svc:price" and ctx.get("svc_id"): return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_PRICE,{"svc_id":ctx["svc_id"],"edit":True},"Введите цену в рублях (например 1500):", [[("Отмена","oc:services")]])
            if text == "oc:svc:dur" and ctx.get("svc_id"): return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_DURATION,{"svc_id":ctx["svc_id"],"edit":True},"Введите длительность в минутах:", [[("30","30"),("45","45"),("60","60")],[("90","90"),("120","120")],[("Отмена","oc:services")]])
            if text == "oc:svc:buf" and ctx.get("svc_id"): return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_BUFFER,{"svc_id":ctx["svc_id"],"edit":True},"Буфер в минутах:", [[("0","0"),("10","10"),("15","15")],[("30","30")],[("Отмена","oc:services")]])
            if text == "oc:svc:toggle" and ctx.get("svc_id"):
                svc=self.catalog.get_service(tenant.id, uuid.UUID(ctx["svc_id"]))
                if svc: self.catalog.update_service(svc, is_active=not svc.is_active); self.db.commit()
                return self._owner_services_list(chat_id,max_user_id,tenant)
            if text == "oc:svc:masters" and ctx.get("svc_id"):
                svc=self.catalog.get_service(tenant.id, uuid.UUID(ctx["svc_id"])); all_m=self.catalog.list_active_masters(tenant.id)
                selected={str(m.id) for m in self.catalog.list_service_masters(tenant.id, svc.id)} if svc else set()
                nctx={"svc_id":ctx["svc_id"],"ms_sel":list(selected)}
                rows=[]
                for m in all_m[:20]:
                    mark="☑" if str(m.id) in selected else "☐"; rows.append([(f"{mark} {m.display_name}","oc:ms:tg:"+str(m.id))])
                rows.append([("Готово","oc:ms:done"),("Отмена","oc:services")])
                return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_MASTERS,nctx,"Выберите специалистов для услуги:", rows)
            return self._owner_services_list(chat_id,max_user_id,tenant)
        if step == sm.OWNER_SERVICE_NAME:
            name=(text or "").strip()
            if len(name)<2: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Название слишком короткое. Введите название услуги:", [[("Отмена","oc:services")]])
            if ctx.get("edit") and ctx.get("svc_id"):
                svc=self.catalog.get_service(tenant.id, uuid.UUID(ctx["svc_id"]))
                if svc: self.catalog.update_service(svc, name=name[:255])
                self.db.commit(); return self._owner_services_list(chat_id,max_user_id,tenant)
            ctx["svc_name"]=name[:255]
            return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_PRICE,ctx,"Введите цену в рублях (например 1500):", [[("Отмена","oc:services")]])
        if step == sm.OWNER_SERVICE_PRICE:
            digits="".join(ch for ch in text if ch.isdigit())
            if not digits: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите цену числом:", [[("Отмена","oc:services")]])
            ctx["svc_price"]=int(digits)
            if ctx.get("edit") and ctx.get("svc_id"):
                svc=self.catalog.get_service(tenant.id, uuid.UUID(ctx["svc_id"]))
                if svc: self.catalog.update_service(svc, price=ctx["svc_price"])
                self.db.commit(); return self._owner_services_list(chat_id,max_user_id,tenant)
            return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_DURATION,ctx,"Длительность в минутах:", [[("30","30"),("45","45"),("60","60")],[("90","90"),("120","120")],[("Отмена","oc:services")]])
        if step == sm.OWNER_SERVICE_DURATION:
            try: dur=int("".join(ch for ch in text if ch.isdigit()))
            except: dur=0
            if dur<5 or dur>480: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите длительность 5-480 мин:", [[("30","30"),("60","60"),("90","90")],[("Отмена","oc:services")]])
            ctx["svc_dur"]=dur
            if ctx.get("edit") and ctx.get("svc_id"):
                svc=self.catalog.get_service(tenant.id, uuid.UUID(ctx["svc_id"]))
                if svc: self.catalog.update_service(svc, duration_minutes=dur)
                self.db.commit(); return self._owner_services_list(chat_id,max_user_id,tenant)
            return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_BUFFER,ctx,"Буфер после услуги (мин):", [[("0","0"),("10","10"),("15","15")],[("30","30")],[("Отмена","oc:services")]])
        if step == sm.OWNER_SERVICE_BUFFER:
            try: buf=int("".join(ch for ch in text if ch.isdigit()))
            except: buf=-1
            if buf<0 or buf>180: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите буфер 0-180 мин:", [[("0","0"),("10","10"),("15","15")]])
            if ctx.get("edit") and ctx.get("svc_id"):
                svc=self.catalog.get_service(tenant.id, uuid.UUID(ctx["svc_id"]))
                if svc: self.catalog.update_service(svc, buffer_minutes=buf)
                self.db.commit(); return self._owner_services_list(chat_id,max_user_id,tenant)
            svc=self.catalog.create_service(tenant.id,name=ctx["svc_name"],price=ctx["svc_price"],duration_minutes=ctx["svc_dur"],buffer_minutes=buf)
            all_m=self.catalog.list_active_masters(tenant.id)
            if not all_m: self.db.commit(); return self._owner_services_list(chat_id,max_user_id,tenant)
            nctx={"svc_id":str(svc.id),"ms_sel":[]}
            rows=[]
            for m in all_m[:20]: rows.append([(f"☐ {m.display_name}","oc:ms:tg:"+str(m.id))])
            rows.append([("Готово","oc:ms:done"),("Пропустить","oc:services")])
            return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SERVICE_MASTERS,nctx,"Услуга создана. Выберите специалистов:", rows)
        if step == sm.OWNER_SERVICE_MASTERS:
            if text.startswith("oc:ms:tg:"):
                mid=text.split(":")[-1]; sel=set(ctx.get("ms_sel") or [])
                if mid in sel: sel.remove(mid)
                else: sel.add(mid)
                ctx["ms_sel"]=list(sel)
                rows=[]
                for m in self.catalog.list_active_masters(tenant.id)[:20]:
                    mark="☑" if str(m.id) in sel else "☐"; rows.append([(f"{mark} {m.display_name}","oc:ms:tg:"+str(m.id))])
                rows.append([("Готово","oc:ms:done"),("Отмена","oc:services")])
                return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Выберите специалистов для услуги:", rows)
            if text == "oc:ms:done":
                mids=[uuid.UUID(x) for x in (ctx.get("ms_sel") or [])]
                self.catalog.set_service_masters(tenant.id, uuid.UUID(ctx["svc_id"]), mids)
                self.db.commit(); return self._owner_services_list(chat_id,max_user_id,tenant)
            return self._owner_services_list(chat_id,max_user_id,tenant)
        if step == sm.OWNER_MASTER_LIST:
            if text == "oc:mst:add": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_MASTER_NAME,{},"Введите имя специалиста:", [[("Отмена","oc:masters")]])
            if text.startswith("oc:mst:edit:"):
                mid=text.split(":")[-1]; m=self.catalog.get_master(tenant.id, uuid.UUID(mid))
                if not m: return self._owner_masters_list(chat_id,max_user_id,tenant)
                return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_MASTER_LIST,{"mst_id":mid},
                    f"Специалист: {m.display_name}\nСтатус: {'активен' if m.is_active else 'скрыт'}",
                    [[("Переименовать","oc:mst:ren"),("Вкл/Скрыть","oc:mst:toggle")],[("Назад","oc:masters")]])
            if text == "oc:mst:ren" and ctx.get("mst_id"): return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_MASTER_NAME,{"mst_id":ctx["mst_id"],"edit":True},"Введите новое имя специалиста:", [[("Отмена","oc:masters")]])
            if text == "oc:mst:toggle" and ctx.get("mst_id"):
                m=self.catalog.get_master(tenant.id, uuid.UUID(ctx["mst_id"]))
                if m: self.catalog.update_master(m, is_active=not m.is_active); self.db.commit()
                return self._owner_masters_list(chat_id,max_user_id,tenant)
            return self._owner_masters_list(chat_id,max_user_id,tenant)
        if step == sm.OWNER_MASTER_NAME:
            name=(text or "").strip()
            if len(name)<2: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите имя специалиста (мин. 2 символа):", [[("Отмена","oc:masters")]])
            if ctx.get("edit") and ctx.get("mst_id"):
                m=self.catalog.get_master(tenant.id, uuid.UUID(ctx["mst_id"]))
                if m: self.catalog.update_master(m, display_name=name[:255]); self.db.commit()
                return self._owner_masters_list(chat_id,max_user_id,tenant)
            self.catalog.create_master(tenant.id, display_name=name[:255]); self.db.commit()
            return self._owner_masters_list(chat_id,max_user_id,tenant)
        if step == sm.OWNER_SCHEDULE_MASTER:
            if text.startswith("oc:sch:m:"): return self._owner_schedule_menu(chat_id,max_user_id,tenant,text.split(":")[-1])
            return self._owner_schedule_master_list(chat_id,max_user_id,tenant)
        if step == sm.OWNER_SCHEDULE_MENU:
            mid=ctx.get("sch_master_id")
            if not mid: return self._owner_schedule_master_list(chat_id,max_user_id,tenant)
            if text == "oc:sch:weekly": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SCHEDULE_DAYS,{**ctx,"wd_sel":[]}, "Выберите рабочие дни, затем «Далее»:", self._weekday_rows([]))
            if text == "oc:sch:view": return self._owner_schedule_view(chat_id,max_user_id,tenant,ctx)
            if text == "oc:sch:close": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_EXCEPTION_DATE,ctx,"Выберите дату для закрытия:", self._date_rows(getattr(tenant,"timezone","Europe/Moscow"),14, tenant=tenant, ctx={k:v for k,v in ctx.items() if k!="master_id"}))
            if text == "oc:sch:list": return self._owner_exception_list(chat_id,max_user_id,tenant,ctx)
            if text in {"oc:schedule","owner:catalog"}: return self._owner_schedule_master_list(chat_id,max_user_id,tenant)
            return self._owner_schedule_menu(chat_id,max_user_id,tenant,mid)
        if step == sm.OWNER_SCHEDULE_DAYS:
            if text == "oc:wd:next":
                if not ctx.get("wd_sel"): return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Выберите хотя бы один рабочий день.", self._weekday_rows([]))
                return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SCHEDULE_START,ctx,"Время начала работы (HH:MM):", self._schedule_time_rows("06:00","23:00",30, back="oc:sch:weekly", manual="oc:tm:manual"))
            if text.startswith("oc:wd:"):
                tail=text.split(":")[-1]
                if tail.lstrip("-").isdigit():
                    d=int(tail); sel=set(ctx.get("wd_sel") or [])
                    if d in sel: sel.remove(d)
                    else: sel.add(d)
                    ctx["wd_sel"]=sorted(sel)
                return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Выберите рабочие дни, затем «Далее»:", self._weekday_rows(ctx.get("wd_sel") or []))
            if text == "oc:sch:weekly": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SCHEDULE_DAYS,{**ctx,"wd_sel":[]}, "Выберите рабочие дни, затем «Далее»:", self._weekday_rows([]))
            return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx.get("sch_master_id"))
        if step == sm.OWNER_SCHEDULE_START:
            t=self._parse_hhmm(text)
            if not t: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите время начала HH:MM, например 10:00", self._schedule_time_rows("08:00","13:30",30, back="oc:sch:weekly", manual="oc:tm:manual"))
            if text == "oc:tm:manual": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите время начала HH:MM, например 09:30", [[("Назад","oc:sch:weekly")]])
            ctx["wh_start"]=t.strftime("%H:%M")
            return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_SCHEDULE_END,ctx,"Время окончания работы (HH:MM):", self._schedule_time_rows("12:00","22:00",30, back="oc:sch:weekly", manual="oc:tm:manual"))
        if step == sm.OWNER_SCHEDULE_END:
            if text == "oc:tm:manual": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите время окончания HH:MM, например 19:30", [[("Назад","oc:sch:weekly")]])
            te=self._parse_hhmm(text); ts=self._parse_hhmm(ctx.get("wh_start",""))
            if not te or not ts or te<=ts: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Конец должен быть позже начала. Введите HH:MM:", self._schedule_time_rows("12:00","22:00",30, back="oc:sch:weekly", manual="oc:tm:manual"))
            rows=[{"weekday":wd,"start_time":ts,"end_time":te,"is_working":wd in set(ctx.get("wd_sel") or [])} for wd in range(7)]
            self.schedule.replace_weekly_hours(tenant.id, uuid.UUID(ctx["sch_master_id"]), rows); self.db.commit()
            return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx["sch_master_id"])
        if step == sm.OWNER_EXCEPTION_DATE:
            if text == "date:manual": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите дату YYYY-MM-DD:", [[("Назад","oc:sch:close_back")]])
            if text == "oc:sch:close_back": return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx.get("sch_master_id"))
            day=self._normalize_date(text)
            if not day: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Неверная дата. Выберите кнопку или YYYY-MM-DD.", self._date_rows(getattr(tenant,"timezone","Europe/Moscow"),14, tenant=tenant, ctx={k:v for k,v in ctx.items() if k!="master_id"}))
            ctx["ex_date"]=day
            return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_EXCEPTION_TYPE,ctx,f"Дата {day}. Что закрыть?", [[("Весь день","oc:ex:dayoff")],[("Интервал времени","oc:ex:block")],[("Назад","oc:sch:close_back")]])
        if step == sm.OWNER_EXCEPTION_TYPE:
            if text == "oc:sch:close_back": return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx.get("sch_master_id"))
            if text == "oc:ex:dayoff":
                from datetime import time as dtime, datetime as dt
                day=dt.strptime(ctx["ex_date"],"%Y-%m-%d").date()
                self.schedule.add_exception(tenant.id, uuid.UUID(ctx["sch_master_id"]), day=day, start_time=dtime(0,0), end_time=dtime(23,59), exc_type="day_off", comment="day off")
                self.db.commit(); return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx["sch_master_id"])
            if text == "oc:ex:block": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_EXCEPTION_START,ctx,"Время начала закрытия (HH:MM):", self._schedule_time_rows("08:00","21:30",30, back="oc:sch:close_back", manual="oc:tm:manual"))
            return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx.get("sch_master_id"))
        if step == sm.OWNER_EXCEPTION_START:
            if text == "oc:tm:manual": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите время начала закрытия HH:MM, например 13:30", [[("Назад","oc:sch:close_back")]])
            t=self._parse_hhmm(text)
            if not t: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите HH:MM, например 13:30:", self._schedule_time_rows("08:00","21:30",30, back="oc:sch:close_back", manual="oc:tm:manual"))
            ctx["ex_start"]=t.strftime("%H:%M")
            return self._owner_catalog_set_step(chat_id,max_user_id,tenant,sm.OWNER_EXCEPTION_END,ctx,"Время окончания закрытия (HH:MM):", self._schedule_time_rows("08:30","22:00",30, back="oc:sch:close_back", manual="oc:tm:manual"))
        if step == sm.OWNER_EXCEPTION_END:
            if text == "oc:tm:manual": return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Введите время окончания закрытия HH:MM, например 16:30", [[("Назад","oc:sch:close_back")]])
            ts=self._parse_hhmm(ctx.get("ex_start","")); te=self._parse_hhmm(text)
            if not ts or not te or te<=ts: return self._owner_catalog_set_step(chat_id,max_user_id,tenant,step,ctx,"Конец должен быть позже начала. Введите HH:MM:", self._schedule_time_rows("08:30","22:00",30, back="oc:sch:close_back", manual="oc:tm:manual"))
            from datetime import datetime as dt
            day=dt.strptime(ctx["ex_date"],"%Y-%m-%d").date()
            self.schedule.add_exception(tenant.id, uuid.UUID(ctx["sch_master_id"]), day=day, start_time=ts, end_time=te, exc_type="blocked", comment="manual block")
            self.db.commit(); return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx["sch_master_id"])
        if step == sm.OWNER_EXCEPTION_LIST:
            if text.startswith("oc:ex:del:"):
                self.schedule.delete_exception(tenant.id, uuid.UUID(text.split(":")[-1])); self.db.commit()
                return self._owner_exception_list(chat_id,max_user_id,tenant,ctx)
            return self._owner_schedule_menu(chat_id,max_user_id,tenant,ctx.get("sch_master_id"))
        self.db.commit(); return self._owner_catalog_menu(chat_id,max_user_id,tenant)
    @staticmethod
    def _normalize_phone(value: str) -> str | None:
        digits = "".join(ch for ch in value if ch.isdigit())
        if len(digits) < 10 or len(digits) > 15:
            return None
        return "+" + digits
