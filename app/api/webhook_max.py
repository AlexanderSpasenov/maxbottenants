import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import verify_max_webhook_secret
from app.db.session import get_db
from app.repositories.webhook_event_repository import WebhookEventRepository
from app.services.max.sender import get_max_client
from app.services.webhooks.idempotency import build_event_key, detect_event_type
from app.services.webhooks.normalizer import normalize_max_event
from app.services.webhooks.processor import WebhookEventProcessor
from app.workers.event_worker import send_outbox_batch

logger = logging.getLogger(__name__)

router = APIRouter(tags=["max-webhook"])

SENSITIVE_KEYS = {
    "phone",
    "customer_phone",
    "customer_phone_encrypted",
    "token",
    "secret",
    "authorization",
    "access_token",
}


def _redact_payload(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in SENSITIVE_KEYS:
                redacted[key] = "***REDACTED***"
            else:
                redacted[key] = _redact_payload(item)
        return redacted
    if isinstance(value, list):
        return [_redact_payload(item) for item in value]
    return value


async def _reply_inline(db: Session, event) -> None:
    """Process a new webhook and drain its replies without worker polling."""
    WebhookEventRepository(db).claim_for_inline(event)
    WebhookEventProcessor(db).process(event, answer_callback=False)

    if (event.event_type or "") == "message_callback":
        try:
            cb_id = normalize_max_event(event.payload or {}).get("callback_id")
            if cb_id:
                await get_max_client().answer_callback(str(cb_id))
        except Exception:
            logger.warning(
                "Inline callback answer failed for event=%s",
                event.event_key,
                exc_info=True,
            )

    settings = get_settings()
    try:
        await send_outbox_batch(
            db=db,
            batch_size=settings.worker_batch_size,
            max_attempts=settings.outbox_max_attempts,
        )
    except Exception:
        logger.exception("Inline outbox drain failed for event=%s", event.event_key)


@router.post("/webhook/max")
async def max_webhook(
    request: Request,
    _: None = Depends(verify_max_webhook_secret),
    db: Session = Depends(get_db),
) -> dict[str, bool | str]:
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    if not isinstance(payload, dict):
        payload = {"_raw": payload}

    payload = _redact_payload(payload)

    event_key = build_event_key(payload)
    event_type = detect_event_type(payload)
    repo = WebhookEventRepository(db)
    event, created = repo.create_received(
        event_key=event_key, event_type=event_type, payload=payload
    )
    db.commit()
    logger.info(
        "Webhook received key=%s type=%s created=%s id=%s",
        event_key,
        event_type,
        created,
        event.id,
    )
    settings = get_settings()
    if created and settings.max_inline_reply_enabled:
        try:
            await _reply_inline(db, event)
        except Exception:
            logger.exception("Inline reply failed for event=%s", event_key)
            try:
                db.refresh(event)
                if event.status == "processing":
                    WebhookEventRepository(db).mark_failed(event, "inline reply failed")
            except Exception:
                logger.exception("Could not requeue failed inline event=%s", event_key)
    return {"ok": True, "event_key": event_key, "duplicate": not created}
