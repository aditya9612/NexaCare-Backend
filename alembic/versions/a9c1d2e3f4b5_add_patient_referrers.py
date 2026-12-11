"""Add referrers master table and patient referred_by_id

Revision ID: a9c1d2e3f4b5
Revises: 8fb192931475
Create Date: 2026-12-07 09:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "a9c1d2e3f4b5"
down_revision: Union[str, tuple[str, ...], None] = "8fb192931475"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    patient_cols = {c["name"] for c in inspector.get_columns("patients")} if "patients" in tables else set()
    patient_indexes = {i["name"] for i in inspector.get_indexes("patients")} if "patients" in tables else set()

    # App bootstrap may already have created patient_referrers. Only create the
    # original referrers table when neither name exists; later d1e2f3a4b5c6
    # renames referrers -> patient_referrers.
    if "referrers" not in tables and "patient_referrers" not in tables:
        op.create_table(
            "referrers",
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
            sa.UniqueConstraint("hospital_id", "phone_key", name="uq_referrers_hospital_phone_key"),
            sa.UniqueConstraint("hospital_id", "internal_doctor_id", name="uq_referrers_hospital_doctor"),
        )
        op.create_index("ix_referrers_id", "referrers", ["id"])
        op.create_index("ix_referrers_hospital_id", "referrers", ["hospital_id"])
        op.create_index("ix_referrers_name", "referrers", ["name"])
        op.create_index("ix_referrers_phone_key", "referrers", ["phone_key"])
        op.create_index("ix_referrers_type", "referrers", ["type"])
        op.create_index("ix_referrers_internal_doctor_id", "referrers", ["internal_doctor_id"])
        op.create_index("ix_referrers_is_deleted", "referrers", ["is_deleted"])
        op.create_index("ix_referrers_created_at", "referrers", ["created_at"])
        tables.add("referrers")

    if "referred_by_id" not in patient_cols:
        op.add_column("patients", sa.Column("referred_by_id", sa.Integer(), nullable=True))
    if "referral_notes" not in patient_cols:
        op.add_column("patients", sa.Column("referral_notes", sa.Text(), nullable=True))
    if "ix_patients_referred_by_id" not in patient_indexes:
        op.create_index("ix_patients_referred_by_id", "patients", ["referred_by_id"])

    fk_target = "patient_referrers" if "patient_referrers" in tables else "referrers"
    if fk_target in tables:
        try:
            op.create_foreign_key(
                "fk_patients_referred_by_id",
                "patients",
                fk_target,
                ["referred_by_id"],
                ["id"],
                ondelete="SET NULL",
            )
        except Exception:
            pass


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    patient_cols = {c["name"] for c in inspector.get_columns("patients")} if "patients" in tables else set()
    patient_indexes = {i["name"] for i in inspector.get_indexes("patients")} if "patients" in tables else set()

    try:
        op.drop_constraint("fk_patients_referred_by_id", "patients", type_="foreignkey")
    except Exception:
        pass
    if "ix_patients_referred_by_id" in patient_indexes:
        op.drop_index("ix_patients_referred_by_id", table_name="patients")
    if "referral_notes" in patient_cols:
        op.drop_column("patients", "referral_notes")
    if "referred_by_id" in patient_cols:
        op.drop_column("patients", "referred_by_id")

    if "referrers" in tables:
        for index_name in (
            "ix_referrers_created_at",
            "ix_referrers_is_deleted",
            "ix_referrers_internal_doctor_id",
            "ix_referrers_type",
            "ix_referrers_phone_key",
            "ix_referrers_name",
            "ix_referrers_hospital_id",
            "ix_referrers_id",
        ):
            try:
                op.drop_index(index_name, table_name="referrers")
            except Exception:
                pass
        op.drop_table("referrers")
