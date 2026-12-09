"""Add barcode_number column to patients table

Revision ID: a2c4e6f8b0d1
Revises: 8fb192931475
Create Date: 2026-12-04 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a2c4e6f8b0d1"
down_revision: Union[str, None] = "8fb192931475"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("patients")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("patients")}

    if "barcode_number" not in existing_cols:
        op.add_column(
            "patients",
            sa.Column("barcode_number", sa.String(length=32), nullable=True),
        )

    if "uq_patients_barcode_number" not in existing_indexes and "ix_patients_barcode_number" not in existing_indexes:
        op.create_index(
            "uq_patients_barcode_number",
            "patients",
            ["barcode_number"],
            unique=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("patients")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("patients")}

    if "uq_patients_barcode_number" in existing_indexes:
        op.drop_index("uq_patients_barcode_number", table_name="patients")
    elif "ix_patients_barcode_number" in existing_indexes:
        op.drop_index("ix_patients_barcode_number", table_name="patients")

    if "barcode_number" in existing_cols:
        op.drop_column("patients", "barcode_number")
