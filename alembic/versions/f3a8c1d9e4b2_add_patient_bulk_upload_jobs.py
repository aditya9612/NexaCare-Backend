"""add_patient_bulk_upload_jobs

Revision ID: f3a8c1d9e4b2
Revises: c2a7e9b4d1f0
Create Date: 2026-12-29 08:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f3a8c1d9e4b2"
down_revision: Union[str, None] = "c2a7e9b4d1f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "patient_bulk_upload_jobs" not in existing_tables:
        op.create_table(
            "patient_bulk_upload_jobs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("job_id", sa.String(length=64), nullable=False),
            sa.Column("hospital_id", sa.Integer(), nullable=True),
            sa.Column("uploaded_by", sa.Integer(), nullable=True),
            sa.Column("filename", sa.String(length=255), nullable=False),
            sa.Column("file_path", sa.String(length=500), nullable=False),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="QUEUED"),
            sa.Column("total_rows", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("processed_rows", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("errors_json", sa.JSON(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("celery_task_id", sa.String(length=100), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["uploaded_by"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_patient_bulk_upload_jobs_id", "patient_bulk_upload_jobs", ["id"], unique=False)
        op.create_index("ix_patient_bulk_upload_jobs_job_id", "patient_bulk_upload_jobs", ["job_id"], unique=True)
        op.create_index(
            "ix_patient_bulk_upload_jobs_hospital_id",
            "patient_bulk_upload_jobs",
            ["hospital_id"],
            unique=False,
        )
        op.create_index(
            "ix_patient_bulk_upload_jobs_uploaded_by",
            "patient_bulk_upload_jobs",
            ["uploaded_by"],
            unique=False,
        )
        op.create_index("ix_patient_bulk_upload_jobs_status", "patient_bulk_upload_jobs", ["status"], unique=False)


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "patient_bulk_upload_jobs" in existing_tables:
        op.drop_index("ix_patient_bulk_upload_jobs_status", table_name="patient_bulk_upload_jobs")
        op.drop_index("ix_patient_bulk_upload_jobs_uploaded_by", table_name="patient_bulk_upload_jobs")
        op.drop_index("ix_patient_bulk_upload_jobs_hospital_id", table_name="patient_bulk_upload_jobs")
        op.drop_index("ix_patient_bulk_upload_jobs_job_id", table_name="patient_bulk_upload_jobs")
        op.drop_index("ix_patient_bulk_upload_jobs_id", table_name="patient_bulk_upload_jobs")
        op.drop_table("patient_bulk_upload_jobs")
