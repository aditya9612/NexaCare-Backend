"""Integrate staff_schedules with nurse_handover_notes and nurse_tasks

Revision ID: e9f1a2b3c4d5
Revises: d1e2f3a4b5c6
Create Date: 2026-12-13 17:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "e9f1a2b3c4d5"
down_revision: Union[str, tuple[str, ...], None] = "d1e2f3a4b5c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _add_staff_schedule_fk(
    table_name: str, index_name: str, fk_name: str
) -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table(table_name):
        return

    columns = {col["name"] for col in inspector.get_columns(table_name)}
    if "staff_schedule_id" not in columns:
        op.add_column(
            table_name,
            sa.Column("staff_schedule_id", sa.Integer(), nullable=True),
        )

    indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
    if index_name not in indexes:
        op.create_index(index_name, table_name, ["staff_schedule_id"], unique=False)

    fks = {fk.get("name") for fk in inspector.get_foreign_keys(table_name)}
    if fk_name not in fks:
        op.create_foreign_key(
            fk_name,
            table_name,
            "staff_schedules",
            ["staff_schedule_id"],
            ["id"],
            ondelete="SET NULL",
        )


def _drop_staff_schedule_fk(
    table_name: str, index_name: str, fk_name: str
) -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table(table_name):
        return

    fks = {fk.get("name") for fk in inspector.get_foreign_keys(table_name)}
    if fk_name in fks:
        op.drop_constraint(fk_name, table_name, type_="foreignkey")

    indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
    if index_name in indexes:
        op.drop_index(index_name, table_name=table_name)

    columns = {col["name"] for col in inspector.get_columns(table_name)}
    if "staff_schedule_id" in columns:
        op.drop_column(table_name, "staff_schedule_id")


def upgrade() -> None:
    _add_staff_schedule_fk(
        "nurse_handover_notes",
        "ix_nurse_handover_notes_staff_schedule_id",
        "fk_nurse_handover_notes_staff_schedule_id",
    )
    _add_staff_schedule_fk(
        "nurse_tasks",
        "ix_nurse_tasks_staff_schedule_id",
        "fk_nurse_tasks_staff_schedule_id",
    )


def downgrade() -> None:
    _drop_staff_schedule_fk(
        "nurse_tasks",
        "ix_nurse_tasks_staff_schedule_id",
        "fk_nurse_tasks_staff_schedule_id",
    )
    _drop_staff_schedule_fk(
        "nurse_handover_notes",
        "ix_nurse_handover_notes_staff_schedule_id",
        "fk_nurse_handover_notes_staff_schedule_id",
    )
