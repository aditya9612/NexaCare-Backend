"""Add referrers master table and patient referred_by_id

Revision ID: a9c1d2e3f4b5
Revises: 8fb192931475, 0ae8c2d8282b
Create Date: 2026-12-07 09:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a9c1d2e3f4b5"
down_revision: Union[str, tuple[str, ...], None] = ("8fb192931475", "0ae8c2d8282b")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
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

    op.add_column("patients", sa.Column("referred_by_id", sa.Integer(), nullable=True))
    op.add_column("patients", sa.Column("referral_notes", sa.Text(), nullable=True))
    op.create_index("ix_patients_referred_by_id", "patients", ["referred_by_id"])
    op.create_foreign_key(
        "fk_patients_referred_by_id",
        "patients",
        "referrers",
        ["referred_by_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_patients_referred_by_id", "patients", type_="foreignkey")
    op.drop_index("ix_patients_referred_by_id", table_name="patients")
    op.drop_column("patients", "referral_notes")
    op.drop_column("patients", "referred_by_id")
    op.drop_index("ix_referrers_created_at", table_name="referrers")
    op.drop_index("ix_referrers_is_deleted", table_name="referrers")
    op.drop_index("ix_referrers_internal_doctor_id", table_name="referrers")
    op.drop_index("ix_referrers_type", table_name="referrers")
    op.drop_index("ix_referrers_phone_key", table_name="referrers")
    op.drop_index("ix_referrers_name", table_name="referrers")
    op.drop_index("ix_referrers_hospital_id", table_name="referrers")
    op.drop_index("ix_referrers_id", table_name="referrers")
    op.drop_table("referrers")
