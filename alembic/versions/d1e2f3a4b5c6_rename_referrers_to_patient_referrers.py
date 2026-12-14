"""Rename referrers table to patient_referrers

Revision ID: d1e2f3a4b5c6
Revises: c9d0e1f2a3b4
Create Date: 2026-12-10 18:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "d1e2f3a4b5c6"
down_revision: Union[str, tuple[str, ...], None] = "c9d0e1f2a3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX_RENAMES = (
    ("uq_referrers_hospital_phone_key", "uq_patient_referrers_hospital_phone_key"),
    ("uq_referrers_hospital_doctor", "uq_patient_referrers_hospital_doctor"),
    ("ix_referrers_id", "ix_patient_referrers_id"),
    ("ix_referrers_hospital_id", "ix_patient_referrers_hospital_id"),
    ("ix_referrers_name", "ix_patient_referrers_name"),
    ("ix_referrers_phone_key", "ix_patient_referrers_phone_key"),
    ("ix_referrers_type", "ix_patient_referrers_type"),
    ("ix_referrers_internal_doctor_id", "ix_patient_referrers_internal_doctor_id"),
    ("ix_referrers_is_deleted", "ix_patient_referrers_is_deleted"),
    ("ix_referrers_created_at", "ix_patient_referrers_created_at"),
)


def _table_names(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _drop_fk_if_exists(table: str, constraint: str) -> None:
    try:
        op.drop_constraint(constraint, table, type_="foreignkey")
    except Exception:
        pass


def upgrade() -> None:
    bind = op.get_bind()
    tables = _table_names(bind)

    if "referrers" in tables and "patient_referrers" in tables:
        _drop_fk_if_exists("patients", "fk_patients_referred_by_id")
        op.execute(
            sa.text(
                """
                INSERT INTO patient_referrers (
                    id, hospital_id, name, phone, phone_key, type,
                    internal_doctor_id, notes, is_deleted, deleted_at, created_at, updated_at
                )
                SELECT
                    id, hospital_id, name, phone, phone_key, type,
                    internal_doctor_id, notes, is_deleted, deleted_at, created_at, updated_at
                FROM referrers r
                WHERE NOT EXISTS (
                    SELECT 1 FROM patient_referrers p WHERE p.id = r.id
                )
                """
            )
        )
        op.drop_table("referrers")
        tables = _table_names(bind)

    if "referrers" in tables and "patient_referrers" not in tables:
        _drop_fk_if_exists("patients", "fk_patients_referred_by_id")
        op.rename_table("referrers", "patient_referrers")
        for old, new in _INDEX_RENAMES:
            try:
                op.execute(sa.text(f"ALTER TABLE patient_referrers RENAME INDEX `{old}` TO `{new}`"))
            except Exception:
                pass

    if "patient_referrers" not in _table_names(bind):
        op.create_table(
            "patient_referrers",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("hospital_id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("phone", sa.String(length=20), nullable=True),
            sa.Column("phone_key", sa.String(length=10), nullable=True),
            sa.Column("type", sa.String(length=20), nullable=False, server_default="OTHER"),
            sa.Column("internal_doctor_id", sa.Integer(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["internal_doctor_id"], ["doctors.id"], ondelete="SET NULL"),
            sa.UniqueConstraint("hospital_id", "phone_key", name="uq_patient_referrers_hospital_phone_key"),
            sa.UniqueConstraint("hospital_id", "internal_doctor_id", name="uq_patient_referrers_hospital_doctor"),
        )
        op.create_index("ix_patient_referrers_id", "patient_referrers", ["id"])
        op.create_index("ix_patient_referrers_hospital_id", "patient_referrers", ["hospital_id"])
        op.create_index("ix_patient_referrers_name", "patient_referrers", ["name"])
        op.create_index("ix_patient_referrers_phone_key", "patient_referrers", ["phone_key"])
        op.create_index("ix_patient_referrers_type", "patient_referrers", ["type"])
        op.create_index("ix_patient_referrers_internal_doctor_id", "patient_referrers", ["internal_doctor_id"])
        op.create_index("ix_patient_referrers_is_deleted", "patient_referrers", ["is_deleted"])
        op.create_index("ix_patient_referrers_created_at", "patient_referrers", ["created_at"])

    if "referred_by_id" not in {c["name"] for c in inspect(bind).get_columns("patients")}:
        op.add_column("patients", sa.Column("referred_by_id", sa.Integer(), nullable=True))
        op.create_index("ix_patients_referred_by_id", "patients", ["referred_by_id"])
    if "referral_notes" not in {c["name"] for c in inspect(bind).get_columns("patients")}:
        op.add_column("patients", sa.Column("referral_notes", sa.Text(), nullable=True))

    _drop_fk_if_exists("patients", "fk_patients_referred_by_id")
    try:
        op.create_foreign_key(
            "fk_patients_referred_by_id",
            "patients",
            "patient_referrers",
            ["referred_by_id"],
            ["id"],
            ondelete="SET NULL",
        )
    except Exception:
        pass


def downgrade() -> None:
    bind = op.get_bind()
    tables = _table_names(bind)
    if "patient_referrers" not in tables:
        return

    _drop_fk_if_exists("patients", "fk_patients_referred_by_id")
    op.rename_table("patient_referrers", "referrers")
    for new, old in ((n, o) for o, n in _INDEX_RENAMES):
        try:
            op.execute(sa.text(f"ALTER TABLE referrers RENAME INDEX `{new}` TO `{old}`"))
        except Exception:
            pass
    try:
        op.create_foreign_key(
            "fk_patients_referred_by_id",
            "patients",
            "referrers",
            ["referred_by_id"],
            ["id"],
            ondelete="SET NULL",
        )
    except Exception:
        pass
