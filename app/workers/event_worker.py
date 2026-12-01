import asyncio
import logging
import time

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import SessionLocal
from app.repositories.booking_repository import BookingRepository
from app.repositories.outbox_repository import OutboxRepository
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.max.sender import send_text
from app.services.webhooks.processor import WebhookEventProcessor

logger = logging.getLogger(__name__)


def process_pending_events(
    batch_size: int = 100,
    stale_after_seconds: int = 300,
    db=None,
) -> int:
    owns_session = db is None
    db = db or SessionLocal()
    try:
        repo = WebhookEventRepository(db)
        events = repo.claim_pending(limit=batch_size, stale_after_seconds=stale_after_seconds)
        processed = 0
        for event in events:
            processor = WebhookEventProcessor(db)
            try:
                processor.process(event)
                processed += 1
            except Exception:
                continue
        return processed
    finally:
        if owns_session:
            db.close()


def _booking_service_master_names(db, booking) -> tuple[str, str]:
    from app.repositories.catalog_repository import CatalogRepository

    catalog = CatalogRepository(db)
    service = catalog.get_service(booking.tenant_id, booking.service_id) if booking.service_id else None
    master = catalog.get_master(booking.tenant_id, booking.master_id) if booking.master_id else None
    return (
        service.name if service is not None else "услуга",
        master.display_name if master is not None else "специалист",
    )


def _booking_localized_when(db, booking) -> str:
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from app.models.tenant import Tenant

    tenant = db.get(Tenant, booking.tenant_id)
    tz_name = getattr(tenant, "timezone", None) or "Europe/Moscow"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Europe/Moscow")

    if booking.slot_start is not None:
        start = booking.slot_start
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        return start.astimezone(tz).strftime("%d.%m.%Y %H:%M")
    if booking.preferred_date:
        try:
            day = datetime.strptime(booking.preferred_date, "%Y-%m-%d").strftime("%d.%m.%Y")
        except Exception:
            day = str(booking.preferred_date)
        if booking.preferred_time_range:
            return f"{day} {booking.preferred_time_range}"
        return day
    return "дата не указана"


def _booking_notice_parts(db, booking) -> tuple[str, str]:
    service_name, master_name = _booking_service_master_names(db, booking)
    when = _booking_localized_when(db, booking)
    return (f"«{service_name}»", f"{master_name} — {when}")


def expire_pending_bookings(db=None) -> int:
    from datetime import UTC, datetime

    from app.repositories.outbox_repository import OutboxRepository
    from app.repositories.tenant_member_repository import TenantMemberRepository

    owns_session = db is None
    db = db or SessionLocal()
    try:
        repo = BookingRepository(db)
        outbox = OutboxRepository(db)
        members = TenantMemberRepository(db)
        expired = repo.expire_pending(datetime.now(UTC))
        for b in expired:
            service_label, master_when = _booking_notice_parts(db, b)
            client_text = (
                f"Бронь на {service_label} к специалисту {master_when} истекла. "
                "Выберите другое время: /start"
            )
            outbox.enqueue(
                tenant_id=b.tenant_id,
                chat_id=b.chat_id,
                payload={"text": client_text, "user_id": b.max_user_id},
                dedupe_key=f"booking:{b.id}:expired_notify:client",
            )
            owner_text = (
                f"Бронь на {service_label} к специалисту {master_when} истекла "
                "(клиент не подтвердил/время ожидания вышло)."
            )
            for owner in members.list_active_owners(b.tenant_id):
                outbox.enqueue(
                    tenant_id=b.tenant_id,
                    chat_id=owner.max_user_id,
                    payload={"text": owner_text},
                    dedupe_key=f"booking:{b.id}:expired_notify:owner:{owner.max_user_id}",
                )
        if expired:
            logger.info("Expired pending bookings: %s", len(expired))
        db.commit()
        return len(expired)
    finally:
        if owns_session:
            db.close()


def send_booking_reminders(db=None) -> int:
    from datetime import UTC, datetime, timedelta
    from sqlalchemy import select

    from app.models.booking import Booking
    from app.repositories.outbox_repository import OutboxRepository
    from app.repositories.tenant_member_repository import TenantMemberRepository

    owns_session = db is None
    db = db or SessionLocal()
    try:
        outbox = OutboxRepository(db)
        members = TenantMemberRepository(db)
        now = datetime.now(UTC)
        sent = 0
        # owner reminders for awaiting_salon older than 2 hours
        owner_due = list(db.scalars(select(Booking).where(
            Booking.status == "awaiting_salon",
            Booking.created_at <= now - timedelta(hours=2),
            Booking.owner_reminder_sent_at.is_(None),
        )).all())
        for b in owner_due:
            service_label, master_when = _booking_notice_parts(db, b)
            for owner in members.list_active_owners(b.tenant_id):
                outbox.enqueue(
                    tenant_id=b.tenant_id,
                    chat_id=owner.max_user_id,
                    payload={
                        "text": (
                            f"Напоминание: заявка на {service_label} к специалисту {master_when} "
                            "ожидает подтверждения более 2 часов."
                        )
                    },
                    dedupe_key=f"booking:{b.id}:owner_reminder:{owner.max_user_id}",
                )
            b.owner_reminder_sent_at = now
            db.add(b)
            sent += 1

        # client reminders for confirmed bookings
        confirmed = list(db.scalars(select(Booking).where(
            Booking.status == "confirmed",
            Booking.slot_start.is_not(None),
            Booking.slot_start > now,
        )).all())
        for b in confirmed:
            delta = b.slot_start - now
            service_label, master_when = _booking_notice_parts(db, b)
            if delta <= timedelta(hours=24) and b.reminder_24h_sent_at is None:
                outbox.enqueue(
                    tenant_id=b.tenant_id, chat_id=b.chat_id,
                    payload={
                        "text": f"Напоминание: вы записаны на {service_label} к специалисту {master_when}.",
                        "user_id": b.max_user_id,
                    },
                    dedupe_key=f"booking:{b.id}:reminder_24h:client",
                )
                b.reminder_24h_sent_at = now
                db.add(b); sent += 1
            if delta <= timedelta(hours=2) and b.reminder_2h_sent_at is None:
                outbox.enqueue(
                    tenant_id=b.tenant_id, chat_id=b.chat_id,
                    payload={
                        "text": f"Напоминание: визит на {service_label} к специалисту {master_when} — менее чем через 2 часа.",
                        "user_id": b.max_user_id,
                    },
                    dedupe_key=f"booking:{b.id}:reminder_2h:client",
                )
                b.reminder_2h_sent_at = now
                db.add(b); sent += 1
        if sent:
            logger.info("Booking reminders sent/marked: %s", sent)
        db.commit()
        return sent
    finally:
        if owns_session:
            db.close()


async def send_outbox_batch(
    *,
    db=None,
    batch_size: int = 100,
    max_attempts: int = 5,
) -> int:
    """Send one claim batch inside a single event loop for connection reuse."""
    owns_session = db is None
    db = db or SessionLocal()
    try:
        repo = OutboxRepository(db)
        messages = repo.claim_pending(limit=batch_size, max_attempts=max_attempts)
        sent = 0
        for msg in messages:
            try:
                payload = msg.payload or {}
                text = str(payload.get("text") or "")
                if not text:
                    repo.mark_failed(msg, "empty payload.text", max_attempts=max_attempts)
                    continue
                send_kwargs = {}
                for key in (
                    "user_id",
                    "chat_id",
                    "attachments",
                    "format",
                    "notify",
                    "disable_link_preview",
                ):
                    if key in payload and payload[key] is not None:
                        send_kwargs[key] = payload[key]
                await send_text(msg.chat_id, text, **send_kwargs)
                repo.mark_sent(msg)
                sent += 1
            except Exception as exc:
                logger.exception("Outbox send failed id=%s", msg.id)
                repo.mark_failed(msg, str(exc), max_attempts=max_attempts)
        return sent
    finally:
        if owns_session:
            db.close()


def process_outbox_messages(batch_size: int = 100, max_attempts: int = 5, db=None) -> int:
    return asyncio.run(
        send_outbox_batch(db=db, batch_size=batch_size, max_attempts=max_attempts)
    )


def run_retention_cleanup() -> dict[str, int | bool]:
    from app.services.admin.retention import RetentionService

    db = SessionLocal()
    try:
        result = RetentionService(db).cleanup(dry_run=False)
        logger.info(
            "Retention cleanup: sent_outbox=%s processed_webhooks=%s sync_logs=%s",
            result.get("sent_outbox_deleted"),
            result.get("processed_webhooks_deleted"),
            result.get("sync_logs_deleted"),
        )
        return result
    finally:
        db.close()


def run() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info(
        "Event worker started; polling interval=%s",
        settings.worker_poll_interval_seconds,
    )
    next_cleanup_at = 0.0
    while True:
        try:
            now_mono = time.monotonic()
            if settings.cleanup_interval_seconds >= 0 and now_mono >= next_cleanup_at:
                try:
                    run_retention_cleanup()
                except Exception:
                    logger.exception("Retention cleanup iteration failed")
                next_cleanup_at = now_mono + max(60, settings.cleanup_interval_seconds)
            expired = expire_pending_bookings()
            reminders = send_booking_reminders()
            processed = process_pending_events(
                batch_size=settings.worker_batch_size,
                stale_after_seconds=settings.worker_stale_processing_seconds,
            )
            sent = process_outbox_messages(
                batch_size=settings.worker_batch_size,
                max_attempts=settings.outbox_max_attempts,
            )
            if processed or sent or expired:
                logger.info(
                    "Processed %s webhook events, sent %s outbox, expired %s bookings",
                    processed,
                    sent,
                    expired,
                )
        except Exception:
            logger.exception("Worker polling iteration failed")
        time.sleep(settings.worker_poll_interval_seconds)


if __name__ == "__main__":
    run()
