from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.webhook import WebhookEvent


class WebhookEventRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_by_event_key(self, event_key: str) -> WebhookEvent | None:
        stmt = select(WebhookEvent).where(WebhookEvent.event_key == event_key)
        return self.db.scalar(stmt)

    def create_received(
        self, *, event_key: str, event_type: str, payload: dict
    ) -> tuple[WebhookEvent, bool]:
        existing = self.get_by_event_key(event_key)
        if existing is not None:
            return existing, False

        event = WebhookEvent(
            id=uuid.uuid4(),
            event_key=event_key,
            event_type=event_type,
            payload=payload,
            status="received",
            attempts=0,
        )
        self.db.add(event)
        try:
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            existing = self.get_by_event_key(event_key)
            if existing is None:
                raise
            return existing, False
        return event, True

    def claim_pending(
        self,
        limit: int = 100,
        stale_after_seconds: int = 300,
        max_attempts: int = 10,
    ) -> list[WebhookEvent]:
        now = datetime.now(UTC)
        stale_before = now - timedelta(seconds=stale_after_seconds)

        # Retry storm guard: events that exhausted their attempts must leave the
        # claim queue permanently instead of being retried forever.
        exhausted_stmt = select(WebhookEvent).where(
            WebhookEvent.attempts >= max_attempts,
            or_(
                WebhookEvent.status.in_(["received", "failed"]),
                and_(
                    WebhookEvent.status == "processing",
                    WebhookEvent.processing_started_at.is_not(None),
                    WebhookEvent.processing_started_at < stale_before,
                ),
            ),
        )
        exhausted = list(self.db.scalars(exhausted_stmt).all())
        for event in exhausted:
            event.status = "dead"
            event.processing_started_at = None
            if not event.last_error:
                event.last_error = f"retry limit reached ({max_attempts} attempts)"
            self.db.add(event)

        stmt = (
            select(WebhookEvent)
            .where(
                WebhookEvent.attempts < max_attempts,
                or_(
                    WebhookEvent.status.in_(["received", "failed"]),
                    and_(
                        WebhookEvent.status == "processing",
                        WebhookEvent.processing_started_at.is_not(None),
                        WebhookEvent.processing_started_at < stale_before,
                    ),
                ),
            )
            .order_by(WebhookEvent.received_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        events = list(self.db.scalars(stmt).all())
        for event in events:
            event.status = "processing"
            event.attempts = (event.attempts or 0) + 1
            event.processing_started_at = now
            event.last_error = None
            self.db.add(event)
        if events or exhausted:
            self.db.commit()
            for event in events:
                self.db.refresh(event)
        return events

    def list_pending(self, limit: int = 100) -> list[WebhookEvent]:
        # Backward-compatible name; now atomically claims events for processing.
        return self.claim_pending(limit=limit)

    def claim_for_inline(self, event: WebhookEvent) -> None:
        """Claim a freshly received event for immediate reply in the webhook request."""
        event.status = "processing"
        event.attempts = (event.attempts or 0) + 1
        event.processing_started_at = datetime.now(UTC)
        self.db.add(event)
        self.db.commit()

    def mark_processed(self, event: WebhookEvent) -> None:
        event.status = "processed"
        event.processed_at = datetime.now(UTC)
        event.processing_started_at = None
        event.last_error = None
        self.db.add(event)
        self.db.commit()

    def mark_failed(self, event: WebhookEvent, error: str) -> None:
        event.status = "failed"
        event.processing_started_at = None
        event.last_error = error[:4000]
        self.db.add(event)
        self.db.commit()

    def stats(self) -> dict[str, int]:
        from sqlalchemy import func

        rows = self.db.execute(
            select(WebhookEvent.status, func.count()).group_by(WebhookEvent.status)
        ).all()
        out = {str(status): int(count) for status, count in rows}
        for key in ["received", "processing", "processed", "failed", "dead"]:
            out.setdefault(key, 0)
        return out
