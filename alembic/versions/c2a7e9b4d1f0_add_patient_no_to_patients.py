"""add_patient_no_to_patients

Revision ID: c2a7e9b4d1f0
Revises: b1e38976b5d8
Create Date: 2026-12-22 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c2a7e9b4d1f0"
down_revision: Union[str, None] = "b1e38976b5d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "patients" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("patients")}
        if "patient_no" not in cols:
            op.add_column(
                "patients",
                sa.Column("patient_no", sa.String(length=50), nullable=True),
            )

        indexes = {ix["name"] for ix in insp.get_indexes("patients")}
        if "ix_patients_patient_no" not in indexes:
            op.create_index("ix_patients_patient_no", "patients", ["patient_no"], unique=False)


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "patients" in existing_tables:
        indexes = {ix["name"] for ix in insp.get_indexes("patients")}
        if "ix_patients_patient_no" in indexes:
            op.drop_index("ix_patients_patient_no", table_name="patients")

        cols = {c["name"] for c in insp.get_columns("patients")}
        if "patient_no" in cols:
            op.drop_column("patients", "patient_no")
