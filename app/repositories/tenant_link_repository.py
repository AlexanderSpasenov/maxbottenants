from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tenant_link import TenantLink


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TenantLinkRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_by_token(self, token: str) -> TenantLink | None:
        token_hash = hash_token(token)
        stmt = select(TenantLink).where(TenantLink.token_hash == token_hash)
        return self.db.scalar(stmt)

    def get_valid_by_token(self, token: str, *, now: datetime | None = None) -> TenantLink | None:
        now = now or datetime.now(UTC)
        token_hash = hash_token(token)
        stmt = (
            select(TenantLink)
            .where(
                TenantLink.token_hash == token_hash,
                TenantLink.used_at.is_(None),
                (TenantLink.expires_at.is_(None) | (TenantLink.expires_at > now)),
            )
            .with_for_update()
        )
        return self.db.scalar(stmt)

    def mark_used(self, link: TenantLink, *, now: datetime | None = None) -> TenantLink:
        link.used_at = now or datetime.now(UTC)
        self.db.add(link)
        self.db.flush()
        return link
