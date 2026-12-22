"""add_appointment_ocr_tables

Revision ID: d4e5f6a7b8c9
Revises: c9e4a1b7d2f3
Create Date: 2026-12-18 12:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7c9e2f1b4d8"
down_revision: Union[str, None] = "c9e4a1b7d2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "appointment_ocr_extractions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("hospital_id", sa.Integer(), nullable=False),
        sa.Column("patient_id", sa.Integer(), nullable=True),
        sa.Column("doctor_id", sa.Integer(), nullable=True),
        sa.Column("department_id", sa.Integer(), nullable=True),
        sa.Column("appointment_id", sa.Integer(), nullable=True),
        sa.Column("combined_draft", sa.JSON(), nullable=True),
        sa.Column("conflicts", sa.JSON(), nullable=True),
        sa.Column("missing_required_fields", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()),
        sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["patient_id"], ["patients.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["doctor_id"], ["doctors.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["department_id"], ["departments.department_id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["appointment_id"], ["appointments.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_appointment_ocr_extractions_id"), "appointment_ocr_extractions", ["id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_extractions_hospital_id"), "appointment_ocr_extractions", ["hospital_id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_extractions_patient_id"), "appointment_ocr_extractions", ["patient_id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_extractions_doctor_id"), "appointment_ocr_extractions", ["doctor_id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_extractions_department_id"), "appointment_ocr_extractions", ["department_id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_extractions_appointment_id"), "appointment_ocr_extractions", ["appointment_id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_extractions_status"), "appointment_ocr_extractions", ["status"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_extractions_created_at"), "appointment_ocr_extractions", ["created_at"], unique=False)

    op.create_table(
        "appointment_ocr_documents",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("extraction_id", sa.Integer(), nullable=False),
        sa.Column("hospital_id", sa.Integer(), nullable=False),
        sa.Column("document_type", sa.String(length=32), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("mime_type", sa.String(length=100), nullable=False),
        sa.Column("file_size", sa.Integer(), nullable=False),
        sa.Column("storage_path", sa.String(length=500), nullable=True),
        sa.Column("extracted_text", sa.Text(), nullable=True),
        sa.Column("extracted_data", sa.JSON(), nullable=True),
        sa.Column("extraction_status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()),
        sa.ForeignKeyConstraint(["extraction_id"], ["appointment_ocr_extractions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_appointment_ocr_documents_id"), "appointment_ocr_documents", ["id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_documents_extraction_id"), "appointment_ocr_documents", ["extraction_id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_documents_hospital_id"), "appointment_ocr_documents", ["hospital_id"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_documents_document_type"), "appointment_ocr_documents", ["document_type"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_documents_extraction_status"), "appointment_ocr_documents", ["extraction_status"], unique=False)
    op.create_index(op.f("ix_appointment_ocr_documents_created_at"), "appointment_ocr_documents", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_appointment_ocr_documents_created_at"), table_name="appointment_ocr_documents")
    op.drop_index(op.f("ix_appointment_ocr_documents_extraction_status"), table_name="appointment_ocr_documents")
    op.drop_index(op.f("ix_appointment_ocr_documents_document_type"), table_name="appointment_ocr_documents")
    op.drop_index(op.f("ix_appointment_ocr_documents_hospital_id"), table_name="appointment_ocr_documents")
    op.drop_index(op.f("ix_appointment_ocr_documents_extraction_id"), table_name="appointment_ocr_documents")
    op.drop_index(op.f("ix_appointment_ocr_documents_id"), table_name="appointment_ocr_documents")
    op.drop_table("appointment_ocr_documents")

    op.drop_index(op.f("ix_appointment_ocr_extractions_created_at"), table_name="appointment_ocr_extractions")
    op.drop_index(op.f("ix_appointment_ocr_extractions_status"), table_name="appointment_ocr_extractions")
    op.drop_index(op.f("ix_appointment_ocr_extractions_appointment_id"), table_name="appointment_ocr_extractions")
    op.drop_index(op.f("ix_appointment_ocr_extractions_department_id"), table_name="appointment_ocr_extractions")
    op.drop_index(op.f("ix_appointment_ocr_extractions_doctor_id"), table_name="appointment_ocr_extractions")
    op.drop_index(op.f("ix_appointment_ocr_extractions_patient_id"), table_name="appointment_ocr_extractions")
    op.drop_index(op.f("ix_appointment_ocr_extractions_hospital_id"), table_name="appointment_ocr_extractions")
    op.drop_index(op.f("ix_appointment_ocr_extractions_id"), table_name="appointment_ocr_extractions")
    op.drop_table("appointment_ocr_extractions")
