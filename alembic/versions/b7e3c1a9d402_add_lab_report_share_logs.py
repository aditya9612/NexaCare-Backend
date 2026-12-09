"""Add lab_report_share_logs table

Revision ID: b7e3c1a9d402
Revises: a2c4e6f8b0d1
Create Date: 2026-12-08 15:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7e3c1a9d402"
down_revision: Union[str, None] = "a2c4e6f8b0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "lab_report_share_logs" not in inspector.get_table_names():
        op.create_table(
            "lab_report_share_logs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("hospital_id", sa.Integer(), sa.ForeignKey("hospitals.id", ondelete="SET NULL"), nullable=True),
            sa.Column("report_id", sa.Integer(), sa.ForeignKey("lab_reports.id", ondelete="CASCADE"), nullable=False),
            sa.Column("patient_id", sa.Integer(), sa.ForeignKey("patients.id", ondelete="CASCADE"), nullable=False),
            sa.Column("sharing_method", sa.String(length=30), nullable=False),
            sa.Column("recipient_details", sa.String(length=255), nullable=False),
            sa.Column("shared_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("shared_at", sa.DateTime(), nullable=False),
            sa.Column("delivery_status", sa.String(length=30), nullable=False),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_lab_report_share_logs_hospital_id", "lab_report_share_logs", ["hospital_id"])
        op.create_index("ix_lab_report_share_logs_report_id", "lab_report_share_logs", ["report_id"])
        op.create_index("ix_lab_report_share_logs_patient_id", "lab_report_share_logs", ["patient_id"])
        op.create_index("ix_lab_report_share_logs_sharing_method", "lab_report_share_logs", ["sharing_method"])
        op.create_index("ix_lab_report_share_logs_shared_by", "lab_report_share_logs", ["shared_by"])
        op.create_index("ix_lab_report_share_logs_shared_at", "lab_report_share_logs", ["shared_at"])
        op.create_index("ix_lab_report_share_logs_delivery_status", "lab_report_share_logs", ["delivery_status"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "lab_report_share_logs" in inspector.get_table_names():
        op.drop_table("lab_report_share_logs")
