"""set_nurse_settings_defaults_to_zero

Revision ID: e9a1c3f5b702
Revises: d8f2a4c6e901
Create Date: 2026-12-18 13:56:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e9a1c3f5b702"
down_revision: Union[str, None] = "d8f2a4c6e901"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "nurse_settings",
        "emergency_alert_acknowledgement_timeout_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("10"),
        server_default=sa.text("0"),
    )
    op.alter_column(
        "nurse_settings",
        "nurse_task_completion_timeout_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("60"),
        server_default=sa.text("0"),
    )
    op.alter_column(
        "nurse_settings",
        "attendance_check_in_grace_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("15"),
        server_default=sa.text("0"),
    )
    op.alter_column(
        "nurse_settings",
        "attendance_check_out_grace_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("60"),
        server_default=sa.text("0"),
    )


def downgrade() -> None:
    op.alter_column(
        "nurse_settings",
        "attendance_check_out_grace_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
        server_default=sa.text("60"),
    )
    op.alter_column(
        "nurse_settings",
        "attendance_check_in_grace_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
        server_default=sa.text("15"),
    )
    op.alter_column(
        "nurse_settings",
        "nurse_task_completion_timeout_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
        server_default=sa.text("60"),
    )
    op.alter_column(
        "nurse_settings",
        "emergency_alert_acknowledgement_timeout_minutes",
        existing_type=sa.Integer(),
        existing_nullable=False,
        existing_server_default=sa.text("0"),
        server_default=sa.text("10"),
    )
