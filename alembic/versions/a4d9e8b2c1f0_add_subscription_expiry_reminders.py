"""add_subscription_expiry_reminders

Revision ID: a4d9e8b2c1f0
Revises: f3a9b7c1d2e4
Create Date: 2026-12-15 13:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a4d9e8b2c1f0"
down_revision: Union[str, None] = "f3a9b7c1d2e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_index(table_name: str, index_name: str, columns: list[str], *, unique: bool = False) -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing = {idx["name"] for idx in insp.get_indexes(table_name)}
    if index_name not in existing:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "subscription_expiry_reminders" not in existing_tables:
        op.create_table(
            "subscription_expiry_reminders",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("subscription_id", sa.Integer(), nullable=False),
            sa.Column("hospital_id", sa.Integer(), nullable=False),
            sa.Column("days_before", sa.Integer(), nullable=False),
            sa.Column("target_expiry_at", sa.DateTime(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="PROCESSING"),
            sa.Column("in_app_status", sa.String(length=20), nullable=False, server_default="PENDING"),
            sa.Column("email_status", sa.String(length=20), nullable=False, server_default="PENDING"),
            sa.Column("whatsapp_status", sa.String(length=20), nullable=False, server_default="PENDING"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("locked_until", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.String(length=500), nullable=True),
            sa.Column("last_attempt_at", sa.DateTime(), nullable=False),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"], ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="RESTRICT"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "subscription_id",
                "days_before",
                "target_expiry_at",
                name="uq_sub_expiry_reminder_milestone",
            ),
        )

    _ensure_index("subscription_expiry_reminders", "ix_subscription_expiry_reminders_id", ["id"])
    _ensure_index(
        "subscription_expiry_reminders",
        "ix_subscription_expiry_reminders_subscription_id",
        ["subscription_id"],
    )
    _ensure_index(
        "subscription_expiry_reminders",
        "ix_subscription_expiry_reminders_hospital_id",
        ["hospital_id"],
    )
    _ensure_index(
        "subscription_expiry_reminders",
        "ix_subscription_expiry_reminders_status",
        ["status"],
    )
    _ensure_index(
        "subscription_expiry_reminders",
        "ix_sub_expiry_reminders_hospital_status",
        ["hospital_id", "status"],
    )

    if "subscription_expiry_reminder_deliveries" not in existing_tables:
        op.create_table(
            "subscription_expiry_reminder_deliveries",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("reminder_id", sa.Integer(), nullable=False),
            sa.Column("hospital_id", sa.Integer(), nullable=False),
            sa.Column("channel", sa.String(length=20), nullable=False),
            sa.Column("recipient_user_id", sa.Integer(), nullable=True),
            sa.Column("recipient_address", sa.String(length=255), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="PENDING"),
            sa.Column("provider_message_id", sa.String(length=120), nullable=True),
            sa.Column("error_message", sa.String(length=500), nullable=True),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_attempt_at", sa.DateTime(), nullable=True),
            sa.Column("sent_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["reminder_id"], ["subscription_expiry_reminders.id"], ondelete="RESTRICT"
            ),
            sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["recipient_user_id"], ["users.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "reminder_id",
                "channel",
                "recipient_address",
                name="uq_sub_reminder_delivery_target",
            ),
        )

    _ensure_index(
        "subscription_expiry_reminder_deliveries",
        "ix_subscription_expiry_reminder_deliveries_id",
        ["id"],
    )
    _ensure_index(
        "subscription_expiry_reminder_deliveries",
        "ix_subscription_expiry_reminder_deliveries_reminder_id",
        ["reminder_id"],
    )
    _ensure_index(
        "subscription_expiry_reminder_deliveries",
        "ix_subscription_expiry_reminder_deliveries_hospital_id",
        ["hospital_id"],
    )
    _ensure_index(
        "subscription_expiry_reminder_deliveries",
        "ix_subscription_expiry_reminder_deliveries_channel",
        ["channel"],
    )
    _ensure_index(
        "subscription_expiry_reminder_deliveries",
        "ix_subscription_expiry_reminder_deliveries_recipient_user_id",
        ["recipient_user_id"],
    )
    _ensure_index(
        "subscription_expiry_reminder_deliveries",
        "ix_subscription_expiry_reminder_deliveries_status",
        ["status"],
    )


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "subscription_expiry_reminder_deliveries" in existing_tables:
        op.drop_table("subscription_expiry_reminder_deliveries")

    if "subscription_expiry_reminders" in existing_tables:
        op.drop_table("subscription_expiry_reminders")
