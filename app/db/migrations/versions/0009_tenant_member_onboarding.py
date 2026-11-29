"""tenant member onboarding

Revision ID: 0009_tenant_member_onboarding
Revises: 0008_admin_audit_and_retention
Create Date: 2026-11-29 00:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0009_tenant_member_onboarding"
down_revision = "0008_admin_audit_and_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_members", sa.Column("onboarding_shown_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(sa.text("UPDATE tenant_members SET onboarding_shown_at = now() WHERE onboarding_shown_at IS NULL"))


def downgrade() -> None:
    op.drop_column("tenant_members", "onboarding_shown_at")
