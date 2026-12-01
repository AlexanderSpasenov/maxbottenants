from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.db.session import get_db
from app.main import create_app
from app.models.booking import Booking
from app.models.catalog import Master, Service, ServiceMaster
from app.models.outbox import OutboxMessage
from app.models.schedule import MasterWorkingHours
from app.models.tenant import Tenant
from app.models.tenant_link import TenantLink
from app.models.tenant_member import TenantMember
from app.repositories.catalog_repository import CatalogRepository
from app.repositories.schedule_repository import ScheduleRepository
from app.repositories.tenant_link_repository import hash_token
from app.workers.event_worker import process_pending_events

pytestmark = pytest.mark.integration


def _client_with_db(db_session):
    app = create_app()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


def _msg(chat_id: int, user_id: int, text: str, mid: str):
    return {
        "update_type": "message_created",
        "timestamp": 1764028800000,
        "message": {
            "mid": mid,
            "chat_id": chat_id,
            "sender": {"user_id": user_id, "name": "Test"},
            "body": {"text": text},
        },
    }


def _seed_barbershop(db):
    t = Tenant(
        slug="barbershop",
        display_name="Барбершоп",
        status="active",
        timezone="Europe/Moscow",
        booking_mode="request_only",
    )
    db.add(t)
    db.flush()
    service = Service(
        tenant_id=t.id,
        external_key="varvaring",
        name="Варваринг",
        price=1500,
        price_type="fixed",
        duration_minutes=60,
        buffer_minutes=0,
        is_active=True,
    )
    master = Master(
        tenant_id=t.id,
        external_key="varvara",
        display_name="Варвара",
        is_active=True,
    )
    db.add_all([service, master])
    db.flush()
    db.add(
        ServiceMaster(
            tenant_id=t.id, service_id=service.id, master_id=master.id, is_active=True
        )
    )
    db.add(TenantMember(tenant_id=t.id, max_user_id=900100, role="owner", is_active=True))
    db.add(
        TenantLink(
            tenant_id=t.id,
            token_hash=hash_token("barbershop-client"),
            link_type="client",
        )
    )
    # Варвара works Mondays 06:00-23:30; no hardcoded 10:00-20:00 window.
    db.add(
        MasterWorkingHours(
            tenant_id=t.id,
            master_id=master.id,
            weekday=0,
            start_time=time(6, 0),
            end_time=time(23, 30),
            is_working=True,
        )
    )
    db.commit()
    return t, service, master


def _next_monday() -> str:
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    days = (0 - today.weekday()) % 7
    if days == 0:
        days = 7
    return (today + timedelta(days=days)).isoformat()


def test_owner_readiness_returns_response_with_configured_setup(db_session):
    _seed_barbershop(db_session)
    client = _client_with_db(db_session)
    r = client.post("/webhook/max", json=_msg(900100, 900100, "owner:readiness", "ready-1"))
    assert r.status_code == 200
    process_pending_events(batch_size=50, db=db_session)

    msgs = (
        db_session.query(OutboxMessage)
        .filter(OutboxMessage.chat_id == 900100)
        .order_by(OutboxMessage.scheduled_at.desc())
        .all()
    )
    assert msgs
    text = (msgs[0].payload or {}).get("text", "")
    assert "Проверка готовности" in text
    assert "Базовая настройка готова" in text
    assert "⚠️" not in text


def test_has_any_working_hours_requires_is_working_and_accepts_tenant_wide(db_session):
    tenant = Tenant(slug="hours-check", display_name="Hours", status="active")
    db_session.add(tenant)
    db_session.flush()
    master = Master(tenant_id=tenant.id, external_key="m", display_name="M", is_active=True)
    db_session.add(master)
    db_session.flush()

    db_session.add(
        MasterWorkingHours(
            tenant_id=tenant.id,
            master_id=master.id,
            weekday=1,
            start_time=time(10, 0),
            end_time=time(18, 0),
            is_working=False,
        )
    )
    db_session.commit()
    schedule = ScheduleRepository(db_session)
    assert schedule.has_any_working_hours(tenant.id, master.id) is False
    assert CatalogRepository(db_session).list_bookable_masters(tenant.id) == []

    # Tenant-wide hours make active masters bookable too.
    db_session.add(
        MasterWorkingHours(
            tenant_id=tenant.id,
            master_id=None,
            weekday=1,
            start_time=time(10, 0),
            end_time=time(18, 0),
            is_working=True,
        )
    )
    db_session.commit()
    assert schedule.has_any_working_hours(tenant.id, master.id) is True
    bookable_masters = CatalogRepository(db_session).list_bookable_masters(tenant.id)
    assert master.id in {m.id for m in bookable_masters}


def test_barbershop_varvaring_with_varvara_offers_evening_slot_and_books(db_session):
    tenant, service, master = _seed_barbershop(db_session)
    client = _client_with_db(db_session)
    target_day = _next_monday()

    for text, mid in [
        ("/start barbershop-client", "bb1"),
        ("1", "bb2"),  # Записаться
        ("1", "bb3"),  # Варваринг
        ("1", "bb4"),  # Варвара
        (target_day, "bb5"),
    ]:
        r = client.post("/webhook/max", json=_msg(100, 200, text, mid))
        assert r.status_code == 200
    process_pending_events(batch_size=50, db=db_session)

    time_msgs = (
        db_session.query(OutboxMessage)
        .filter(OutboxMessage.chat_id == 100)
        .order_by(OutboxMessage.scheduled_at.desc())
        .all()
    )
    time_payload = "\n".join(str(m.payload) for m in time_msgs)
    assert "Выберите время" in time_payload
    # The real working window must be used, including morning and late evening.
    assert "06:00" in time_payload
    assert "22:00" in time_payload

    for text, mid in [
        ("22:00", "bb6"),
        ("Иван", "bb7"),
        ("+79990000000", "bb8"),
        ("1", "bb9"),
    ]:
        r = client.post("/webhook/max", json=_msg(100, 200, text, mid))
        assert r.status_code == 200
    process_pending_events(batch_size=50, db=db_session)

    booking = db_session.query(Booking).filter_by(tenant_id=tenant.id).one()
    assert booking.service_id == service.id
    assert booking.master_id == master.id
    assert booking.status == "awaiting_salon"
    assert booking.preferred_time_range == "22:00"
    assert booking.slot_start is not None
    local = booking.slot_start.astimezone(ZoneInfo("Europe/Moscow"))
    assert local.strftime("%H:%M") == "22:00"
