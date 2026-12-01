import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.api.webhook_max as webhook_max
import app.services.max.sender as sender
from app.core.config import get_settings
from app.db.session import get_db
from app.main import create_app
from app.models.outbox import OutboxMessage
from app.models.tenant import Tenant
from app.repositories.webhook_event_repository import WebhookEventRepository

pytestmark = pytest.mark.integration


class _FakeMaxClient:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.answered: list[str] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return {"ok": True}

    async def answer_callback(self, callback_id, **kwargs):
        self.answered.append(str(callback_id))
        return {"ok": True}


@pytest.fixture()
def inline_client(db_session, monkeypatch):
    monkeypatch.setenv("MAX_WEBHOOK_SECRET", "")
    monkeypatch.setenv("MAX_INLINE_REPLY_ENABLED", "true")
    get_settings.cache_clear()

    app = create_app()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    fake_max = _FakeMaxClient()
    monkeypatch.setattr(sender, "get_max_client", lambda: fake_max)
    monkeypatch.setattr(webhook_max, "get_max_client", lambda: fake_max)

    try:
        yield TestClient(app), fake_max
    finally:
        get_settings.cache_clear()


def test_webhook_replies_without_waiting_for_worker(db_session, inline_client):
    db_session.add(
        Tenant(
            slug="barbershop",
            display_name="Барбершоп",
            status="active",
            timezone="Europe/Moscow",
            booking_mode="request_only",
        )
    )
    db_session.commit()

    payload = json.loads(
        Path("tests/fixtures/max/bot_started_real.masked.json").read_text(encoding="utf-8")
    )
    payload["payload"] = "barbershop"
    client, fake_max = inline_client

    response = client.post("/webhook/max", json=payload)
    assert response.status_code == 200
    event_key = response.json()["event_key"]

    event = WebhookEventRepository(db_session).get_by_event_key(event_key)
    assert event is not None
    assert event.status == "processed"
    assert event.processed_at is not None

    outbox = (
        db_session.query(OutboxMessage)
        .filter(OutboxMessage.chat_id == payload["chat_id"])
        .all()
    )
    assert len(outbox) == 1
    assert outbox[0].status == "sent"
    assert any("Добро пожаловать" in item["text"] for item in fake_max.sent)

    duplicate = client.post("/webhook/max", json=payload)
    assert duplicate.json()["duplicate"] is True
    assert len(fake_max.sent) == 1
