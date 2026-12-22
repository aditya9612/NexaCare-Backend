"""add_assigned_doctor_to_patients

Revision ID: 9c4e7a2b5d10
Revises: e9a1c3f5b702
Create Date: 2026-12-18 17:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "9c4e7a2b5d10"
down_revision: Union[str, None] = "e9a1c3f5b702"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("patients", sa.Column("assigned_doctor_id", sa.Integer(), nullable=True))
    op.create_index(op.f("ix_patients_assigned_doctor_id"), "patients", ["assigned_doctor_id"], unique=False)
    op.create_foreign_key(
        "fk_patients_assigned_doctor_id_doctors",
        "patients",
        "doctors",
        ["assigned_doctor_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_patients_assigned_doctor_id_doctors", "patients", type_="foreignkey")
    op.drop_index(op.f("ix_patients_assigned_doctor_id"), table_name="patients")
    op.drop_column("patients", "assigned_doctor_id")
