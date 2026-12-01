import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.session import get_db
from app.main import create_app
from app.models.catalog import Master, Service, ServiceMaster
from app.models.outbox import OutboxMessage
from app.models.tenant import Tenant
from app.models.tenant_link import TenantLink
from app.repositories.tenant_link_repository import hash_token
from app.workers.event_worker import process_pending_events

pytestmark = pytest.mark.integration


def _client_with_db(db_session):
    app = create_app()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


def test_callback_payload_routed_as_text(db_session):
    t = Tenant(slug="salon-cb", display_name="Salon CB", status="active")
    db_session.add(t)
    db_session.flush()
    s = Service(
        tenant_id=t.id, external_key="svc1", name="Svc", price=1000,
        price_type="fixed", duration_minutes=60, buffer_minutes=0, is_active=True,
    )
    m = Master(tenant_id=t.id, external_key="m1", display_name="M", is_active=True)
    db_session.add_all([s, m])
    db_session.flush()
    db_session.add(ServiceMaster(tenant_id=t.id, service_id=s.id, master_id=m.id, is_active=True))
    db_session.add(
        TenantLink(tenant_id=t.id, token_hash=hash_token("cb-token"), link_type="client")
    )
    db_session.commit()

    client = _client_with_db(db_session)
    r = client.post("/webhook/max", json={
        "update_type": "message_created",
        "timestamp": 1,
        "message": {
            "mid": "m1", "chat_id": 100, "sender": {"user_id": 200, "name": "T"},
            "body": {"text": "/start cb-token"},
        },
    })
    assert r.status_code == 200

    r = client.post("/webhook/max", json={
        "update_type": "message_callback",
        "timestamp": 2,
        "callback": {"callback_id": "cb1", "chat_id": 100, "user_id": 200, "payload": "1"},
    })
    assert r.status_code == 200
    process_pending_events(batch_size=50, db=db_session)


def test_real_message_created_fixture_enqueues_dialog_reply(db_session):
    tenant = Tenant(slug="salon-a", display_name="Salon A", status="active")
    db_session.add(tenant)
    db_session.commit()
    payload = json.loads(
        Path("tests/fixtures/max/message_created_real.masked.json").read_text(encoding="utf-8")
    )
    client = _client_with_db(db_session)
    r = client.post("/webhook/max", json=payload)
    assert r.status_code == 200
    process_pending_events(batch_size=50, db=db_session)
    # sender.user_id is the real recipient for direct MAX dialog replies
    msgs = db_session.query(OutboxMessage).filter(OutboxMessage.chat_id == 598881000).all()
    assert msgs
    reply = next(m for m in msgs if "Salon A" in (m.payload or {}).get("text", ""))
    assert (reply.payload or {}).get("user_id") == 24678000
    atts = (reply.payload or {}).get("attachments") or []
    assert atts and atts[0].get("type") == "inline_keyboard"


def test_start_without_slug_returns_menu_for_known_tenant(db_session):
    tenant = Tenant(slug="salon-a", display_name="Salon A", status="active")
    db_session.add(tenant)
    db_session.commit()
    client = _client_with_db(db_session)

    def send(text, mid):
        return client.post("/webhook/max", json={
            "update_type": "message_created",
            "timestamp": 1,
            "message": {
                "mid": mid, "chat_id": 700, "sender": {"user_id": 701, "name": "T"},
                "body": {"text": text},
            },
        })

    assert send("/start salon-a", "m1").status_code == 200
    process_pending_events(batch_size=50, db=db_session)
    assert send("/start", "m2").status_code == 200
    process_pending_events(batch_size=50, db=db_session)

    msgs = (
        db_session.query(OutboxMessage)
        .filter(OutboxMessage.chat_id == 700)
        .order_by(OutboxMessage.scheduled_at.asc())
        .all()
    )
    texts = [(m.payload or {}).get("text", "") for m in msgs]
    assert len(texts) >= 2
    assert "Выберите действие" in texts[-1]
    assert (msgs[-1].payload or {}).get("user_id") == 701


def test_bot_started_deep_link_enters_client_mode(db_session):
    tenant = Tenant(slug="salon-a", display_name="Salon A", status="active")
    db_session.add(tenant)
    db_session.commit()
    payload = json.loads(
        Path("tests/fixtures/max/bot_started_real.masked.json").read_text(encoding="utf-8")
    )
    client = _client_with_db(db_session)
    r = client.post("/webhook/max", json=payload)
    assert r.status_code == 200
    process_pending_events(batch_size=50, db=db_session)

    msgs = db_session.query(OutboxMessage).filter(OutboxMessage.chat_id == 563150000).all()
    assert msgs
    texts = [(m.payload or {}).get("text", "") for m in msgs]
    assert any("Добро пожаловать в «Salon A»" in t for t in texts)
    assert not any("Кто вы?" in t for t in texts)
    reply = next(m for m in msgs if "Добро пожаловать" in (m.payload or {}).get("text", ""))
    assert (reply.payload or {}).get("user_id") == 56253000
    serialized = str([m.payload for m in msgs])
    assert "Записаться" in serialized
    assert "Мои заявки" in serialized
