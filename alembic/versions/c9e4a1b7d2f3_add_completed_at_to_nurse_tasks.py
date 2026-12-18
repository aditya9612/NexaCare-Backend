"""Add completed_at column to nurse_tasks

Revision ID: c9e4a1b7d2f3
Revises: f3a9b7c1d2e4
Create Date: 2026-12-15 19:33:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "c9e4a1b7d2f3"
down_revision: Union[str, tuple[str, ...], None] = "f3a9b7c1d2e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table("nurse_tasks"):
        return

    columns = {col["name"] for col in inspector.get_columns("nurse_tasks")}
    if "completed_at" not in columns:
        op.add_column(
            "nurse_tasks",
            sa.Column("completed_at", sa.DateTime(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table("nurse_tasks"):
        return

    columns = {col["name"] for col in inspector.get_columns("nurse_tasks")}
    if "completed_at" in columns:
        op.drop_column("nurse_tasks", "completed_at")
