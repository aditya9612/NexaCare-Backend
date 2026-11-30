"""add_modules_table_and_expires_at_to_hospital_modules

Revision ID: 090c44b9631b
Revises: 8c265bfd35f0
Create Date: 2026-11-25 15:00:35.955974

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


revision: str = '090c44b9631b'
down_revision: Union[str, None] = '8c265bfd35f0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CANONICAL_MODULES = [
    ("PATIENT_MGMT", "Patient Management", "FOUNDATIONAL", "Core clinical records, vitals, documents"),
    ("DOCTOR_MGMT", "Doctor Management", "FOUNDATIONAL", "Doctor directory, profiles, schedules"),
    ("NURSE_MGMT", "Nurse Management", "FOUNDATIONAL", "Nurse stations, shifts, patient updates"),
    ("STAFF_MGMT", "Staff Management", "FOUNDATIONAL", "Hospital staff directory and departments"),
    ("APPOINTMENTS", "Appointments & Queues", "FOUNDATIONAL", "Scheduling, token generation, triage"),
    ("BILLING", "Billing & Tariffs", "FOUNDATIONAL", "Invoices, payments, room tariffs, discharge bills"),
    ("PHARMACY", "Pharmacy & Dispensary", "FOUNDATIONAL", "Medications, inventory, prescriptions"),
    ("LABORATORY", "Laboratory & Diagnostics", "FOUNDATIONAL", "Diagnostic tests, orders, lab reports"),
    ("INVENTORY", "Hospital Inventory", "FOUNDATIONAL", "Stock items, consumables, vendors"),
    ("BED_MGMT", "Bed Allocation", "FOUNDATIONAL", "Wards, rooms, bed status, inpatient care"),
    ("ICU_TELEMETRY", "ICU Telemetry", "FOUNDATIONAL", "Bedside monitor vital reading and alerts"),
    ("REPORTS", "Reports & Analytics", "FOUNDATIONAL", "Clinical, administrative, and financial reporting"),
    ("SETTINGS", "Hospital Settings", "FOUNDATIONAL", "Operational rules, tenant configurations, RBAC"),
    ("NOTIFICATIONS", "Notifications", "FOUNDATIONAL", "In-app notifications and real-time alerts"),
    ("VOICE_REMIND", "Voice Call Reminders", "COMMERCIAL", "Automated outbound voice call reminders"),
    ("VOICE_ASSISTANT", "Voice AI Assistant", "COMMERCIAL", "Interactive voice appointment booking agent"),
    ("AI_ASSISTANT", "AI Clinical Copilot", "COMMERCIAL", "AI chatbot, clinical notes summarization, FAQ"),
    ("WHATSAPP", "WhatsApp Messaging", "COMMERCIAL", "WhatsApp notifications and appointment alerts"),
]


def upgrade() -> None:
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    tables = inspector.get_table_names()

    # 1. Create modules table if not exists
    if "modules" not in tables:
        op.create_table(
            "modules",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("code", sa.String(length=50), nullable=False),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("tier", sa.String(length=20), nullable=False, server_default="FOUNDATIONAL"),
            sa.Column("description", sa.String(length=255), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()),
            sa.UniqueConstraint("code", name="uq_modules_code"),
        )
        op.create_index("ix_modules_code", "modules", ["code"])

    # 2. Add expires_at to hospital_modules if not exists
    if "hospital_modules" in tables:
        hosp_cols = [col["name"] for col in inspector.get_columns("hospital_modules")]
        if "expires_at" not in hosp_cols:
            op.add_column("hospital_modules", sa.Column("expires_at", sa.DateTime(), nullable=True))
    else:
        op.create_table(
            "hospital_modules",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("hospital_id", sa.Integer(), sa.ForeignKey("hospitals.id", ondelete="CASCADE"), nullable=False),
            sa.Column("module_code", sa.String(length=50), sa.ForeignKey("modules.code", ondelete="CASCADE"), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="ACTIVE"),
            sa.Column("activated_at", sa.DateTime(), nullable=True, server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), onupdate=sa.func.now()),
            sa.UniqueConstraint("hospital_id", "module_code", name="uq_hospital_module"),
        )
        op.create_index("ix_hospital_modules_lookup", "hospital_modules", ["hospital_id", "is_active"])

    # 3. Seed canonical 18 modules idempotently
    for code, name, tier, desc in CANONICAL_MODULES:
        conn.execute(
            sa.text(
                "INSERT INTO modules (code, name, tier, description, is_active, created_at, updated_at) "
                "VALUES (:code, :name, :tier, :desc, 1, NOW(), NOW()) "
                "ON DUPLICATE KEY UPDATE name = :name, tier = :tier, description = :desc"
            ),
            {"code": code, "name": name, "tier": tier, "desc": desc},
        )


def downgrade() -> None:
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    tables = inspector.get_table_names()

    if "hospital_modules" in tables:
        hosp_cols = [col["name"] for col in inspector.get_columns("hospital_modules")]
        if "expires_at" in hosp_cols:
            op.drop_column("hospital_modules", "expires_at")
