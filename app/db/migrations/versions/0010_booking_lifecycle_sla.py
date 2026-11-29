"""booking lifecycle and sla fields

Revision ID: 0010_booking_lifecycle_sla
Revises: 0009_tenant_member_onboarding
Create Date: 2026-11-29 01:00:00
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_booking_lifecycle_sla"
down_revision = "0009_tenant_member_onboarding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bookings", sa.Column("service_end_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("buffer_minutes_snapshot", sa.Integer(), nullable=True))
    op.add_column("bookings", sa.Column("reminder_24h_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("reminder_2h_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("bookings", sa.Column("owner_reminder_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(sa.text("UPDATE bookings SET buffer_minutes_snapshot = 0 WHERE buffer_minutes_snapshot IS NULL"))
    op.execute(sa.text(
        """
        UPDATE bookings
        SET service_end_at = CASE
            WHEN slot_start IS NOT NULL AND duration_snapshot IS NOT NULL
                THEN slot_start + make_interval(mins => duration_snapshot)
            ELSE slot_end
        END
        WHERE service_end_at IS NULL
        """
    ))


def downgrade() -> None:
    op.drop_column("bookings", "owner_reminder_sent_at")
    op.drop_column("bookings", "reminder_2h_sent_at")
    op.drop_column("bookings", "reminder_24h_sent_at")
    op.drop_column("bookings", "buffer_minutes_snapshot")
    op.drop_column("bookings", "service_end_at")
