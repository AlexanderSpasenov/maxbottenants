from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.models.booking import Booking
from app.models.catalog import Master, Service
from app.models.outbox import OutboxMessage
from app.models.tenant import Tenant
from app.workers.event_worker import expire_pending_bookings, send_booking_reminders

pytestmark = pytest.mark.integration


def _next_2200_utc() -> datetime:
    tz = ZoneInfo("Europe/Moscow")
    local_now = datetime.now(tz)
    candidate = local_now.replace(hour=22, minute=0, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def _seed(db, *, status: str, expires_at=None, slot_start=None):
    tenant = Tenant(
        slug="notices",
        display_name="Салон",
        status="active",
        timezone="Europe/Moscow",
        booking_mode="request_only",
    )
    db.add(tenant)
    db.flush()
    service = Service(
        tenant_id=tenant.id,
        external_key="varvaring",
        name="Варваринг",
        price=1500,
        price_type="fixed",
        duration_minutes=60,
        buffer_minutes=0,
        is_active=True,
    )
    master = Master(
        tenant_id=tenant.id, external_key="varvara", display_name="Варвара", is_active=True
    )
    db.add_all([service, master])
    db.flush()
    booking = Booking(
        tenant_id=tenant.id,
        max_user_id=200,
        chat_id=100,
        service_id=service.id,
        master_id=master.id,
        slot_start=slot_start,
        slot_end=(slot_start + timedelta(hours=1)) if slot_start else None,
        preferred_date=(slot_start.astimezone(UTC).strftime("%Y-%m-%d") if slot_start else None),
        preferred_time_range="22:00",
        status=status,
        booking_mode="request_only",
        duration_snapshot=60,
        buffer_minutes_snapshot=0,
        customer_name_snapshot="Иван",
        expires_at=expires_at,
    )
    db.add(booking)
    db.commit()
    return tenant, booking


def _texts(db, tenant_id):
    return [
        (m.payload or {}).get("text", "")
        for m in db.query(OutboxMessage).filter(OutboxMessage.tenant_id == tenant_id).all()
    ]


def test_client_reminder_includes_service_master_and_localized_time(db_session):
    slot_start = _next_2200_utc()
    tenant, booking = _seed(db_session, status="confirmed", slot_start=slot_start)

    assert send_booking_reminders(db=db_session) >= 1

    texts = _texts(db_session, tenant.id)
    reminder = next(t for t in texts if "Напоминание" in t)
    assert "Варваринг" in reminder
    assert "Варвара" in reminder
    assert "22:00" in reminder
    assert "Заявка #" not in reminder
    assert str(booking.id) not in reminder
    # Localized DD.MM.YYYY date, not a bare UUID.
    assert any(part.count(".") == 2 for part in reminder.split())


def test_expiry_notice_includes_service_master_and_localized_time(db_session):
    now = datetime.now(UTC)
    slot_start = _next_2200_utc()
    tenant, booking = _seed(
        db_session,
        status="pending_confirmation",
        expires_at=now - timedelta(minutes=1),
        slot_start=slot_start,
    )

    assert expire_pending_bookings(db=db_session) == 1

    texts = _texts(db_session, tenant.id)
    expiry = next(t for t in texts if "истекла" in t)
    assert "Варваринг" in expiry
    assert "Варвара" in expiry
    assert "22:00" in expiry
    assert "Заявка #" not in expiry
    assert str(booking.id) not in expiry
