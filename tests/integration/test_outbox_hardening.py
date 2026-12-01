from datetime import UTC, datetime, timedelta

import pytest

from app.repositories.outbox_repository import OutboxRepository

pytestmark = pytest.mark.integration


def _make_due(db_session, msg) -> None:
    # Production applies backoff, so force a clearly past due time for determinism.
    msg.next_attempt_at = datetime.now(UTC) - timedelta(seconds=60)
    db_session.add(msg)
    db_session.commit()


def test_outbox_dead_after_max_attempts(db_session):
    repo = OutboxRepository(db_session)
    msg = repo.enqueue(tenant_id=None, chat_id=123, payload={"text": "hi"}, dedupe_key="k1")
    db_session.commit()

    # simulate attempts
    for i in range(3):
        claimed = repo.claim_pending(limit=10, max_attempts=3)
        assert len(claimed) == 1
        m = claimed[0]
        repo.mark_failed(m, f"err{i+1}", max_attempts=3)
        db_session.refresh(msg)
        if msg.status != "dead":
            _make_due(db_session, msg)

    assert msg.status == "dead"
    assert msg.attempts == 3
    assert "err3" in (msg.last_error or "")

    requeued = repo.requeue_dead(limit=10)
    assert requeued == 1
    db_session.refresh(msg)
    assert msg.status == "pending"
    assert msg.last_error is None
    assert msg.attempts == 3

    # dead-letter again, then requeue with attempts reset
    repo.mark_failed(msg, "again-final", max_attempts=3)
    db_session.refresh(msg)
    assert msg.status == "dead"
    repo.requeue_dead(limit=10, reset_attempts=True)
    db_session.refresh(msg)
    assert msg.attempts == 0
    for i in range(3):
        claimed = repo.claim_pending(limit=10, max_attempts=3)
        assert len(claimed) == 1
        m = claimed[0]
        repo.mark_failed(m, f"again{i+1}", max_attempts=3)
        db_session.refresh(msg)
        if msg.status != "dead":
            _make_due(db_session, msg)
    assert msg.status == "dead"
    repo.requeue_dead(limit=10, reset_attempts=True)
    db_session.refresh(msg)
    assert msg.status == "pending"
    assert msg.attempts == 0

    stats = repo.stats()
    assert stats["pending"] >= 1
    assert stats["dead"] == 0
