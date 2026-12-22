"""add_nurse_settings

Revision ID: d8f2a4c6e901
Revises: c9e4a1b7d2f3
Create Date: 2026-12-17 16:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d8f2a4c6e901"
down_revision: Union[str, None] = "c9e4a1b7d2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "nurse_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("hospital_id", sa.Integer(), nullable=False),
        sa.Column(
            "emergency_alert_acknowledgement_timeout_minutes",
            sa.Integer(),
            server_default=sa.text("10"),
            nullable=False,
        ),
        sa.Column(
            "nurse_task_completion_timeout_minutes",
            sa.Integer(),
            server_default=sa.text("60"),
            nullable=False,
        ),
        sa.Column(
            "attendance_check_in_grace_minutes",
            sa.Integer(),
            server_default=sa.text("15"),
            nullable=False,
        ),
        sa.Column(
            "attendance_check_out_grace_minutes",
            sa.Integer(),
            server_default=sa.text("60"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_nurse_settings_created_at"), "nurse_settings", ["created_at"], unique=False)
    op.create_index(op.f("ix_nurse_settings_hospital_id"), "nurse_settings", ["hospital_id"], unique=True)
    op.create_index(op.f("ix_nurse_settings_id"), "nurse_settings", ["id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_nurse_settings_id"), table_name="nurse_settings")
    op.drop_index(op.f("ix_nurse_settings_hospital_id"), table_name="nurse_settings")
    op.drop_index(op.f("ix_nurse_settings_created_at"), table_name="nurse_settings")
    op.drop_table("nurse_settings")
