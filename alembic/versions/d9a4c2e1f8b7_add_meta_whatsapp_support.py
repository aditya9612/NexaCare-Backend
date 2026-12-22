"""add_meta_whatsapp_support

Revision ID: d9a4c2e1f8b7
Revises: c8f2e4a1b9d3
Create Date: 2026-12-16 17:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9a4c2e1f8b7"
down_revision: Union[str, None] = "c8f2e4a1b9d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_fk(insp, table: str, cols: list[str], ref_table: str) -> bool:
    for fk in insp.get_foreign_keys(table):
        if fk.get("referred_table") == ref_table and fk.get("constrained_columns") == cols:
            return True
    return False


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    # 1. Create hospital_whatsapp_configs if not present
    if "hospital_whatsapp_configs" not in existing_tables:
        op.create_table(
            "hospital_whatsapp_configs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("hospital_id", sa.Integer(), nullable=False),
            sa.Column("provider", sa.String(length=30), nullable=True),
            sa.Column("meta_phone_number_id", sa.String(length=64), nullable=True),
            sa.Column("meta_waba_id", sa.String(length=64), nullable=True),
            sa.Column("meta_access_token_encrypted", sa.Text(), nullable=True),
            sa.Column("meta_graph_api_version", sa.String(length=20), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("hospital_id", name="uq_hospital_whatsapp_configs_hospital_id"),
        )
        op.create_index("ix_hospital_whatsapp_configs_id", "hospital_whatsapp_configs", ["id"], unique=False)
        op.create_index("ix_hospital_whatsapp_configs_hospital_id", "hospital_whatsapp_configs", ["hospital_id"], unique=False)
        op.create_index("ix_hospital_whatsapp_configs_provider", "hospital_whatsapp_configs", ["provider"], unique=False)
        op.create_index(
            "ix_hospital_whatsapp_configs_meta_phone_number_id",
            "hospital_whatsapp_configs",
            ["meta_phone_number_id"],
            unique=True,
        )

    # 2. Additive columns on whatsapp_messages
    if "whatsapp_messages" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("whatsapp_messages")}
        indexes = {ix["name"] for ix in insp.get_indexes("whatsapp_messages")}
        if "hospital_id" not in cols:
            op.add_column("whatsapp_messages", sa.Column("hospital_id", sa.Integer(), nullable=True))
        if "template_language" not in cols:
            op.add_column("whatsapp_messages", sa.Column("template_language", sa.String(length=15), nullable=True))
        if "template_params" not in cols:
            op.add_column("whatsapp_messages", sa.Column("template_params", sa.Text(), nullable=True))
        if "provider" not in cols:
            op.add_column("whatsapp_messages", sa.Column("provider", sa.String(length=30), nullable=True))
        if "idempotency_key" not in cols:
            op.add_column("whatsapp_messages", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
        if "error_code" not in cols:
            op.add_column("whatsapp_messages", sa.Column("error_code", sa.String(length=50), nullable=True))

        if "ix_whatsapp_messages_hospital_id" not in indexes:
            op.create_index("ix_whatsapp_messages_hospital_id", "whatsapp_messages", ["hospital_id"], unique=False)
        if "ix_whatsapp_messages_provider" not in indexes:
            op.create_index("ix_whatsapp_messages_provider", "whatsapp_messages", ["provider"], unique=False)
        if "ix_whatsapp_messages_idempotency_key" not in indexes:
            op.create_index("ix_whatsapp_messages_idempotency_key", "whatsapp_messages", ["idempotency_key"], unique=True)
        if "hospitals" in existing_tables and not _has_fk(insp, "whatsapp_messages", ["hospital_id"], "hospitals"):
            op.create_foreign_key(
                "fk_whatsapp_messages_hospital_id",
                "whatsapp_messages",
                "hospitals",
                ["hospital_id"],
                ["id"],
                ondelete="SET NULL",
            )

    # 3. Additive columns & multi-tenant template uniqueness on whatsapp_templates
    if "whatsapp_templates" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("whatsapp_templates")}
        indexes = {ix["name"]: ix for ix in insp.get_indexes("whatsapp_templates")}
        uniques = {uc["name"] for uc in insp.get_unique_constraints("whatsapp_templates")}

        if "hospital_id" not in cols:
            op.add_column("whatsapp_templates", sa.Column("hospital_id", sa.Integer(), nullable=True))
        if "approval_status" not in cols:
            op.add_column("whatsapp_templates", sa.Column("approval_status", sa.String(length=30), nullable=True))
        if "provider_template_id" not in cols:
            op.add_column("whatsapp_templates", sa.Column("provider_template_id", sa.String(length=100), nullable=True))

        if "ix_whatsapp_templates_hospital_id" not in indexes:
            op.create_index("ix_whatsapp_templates_hospital_id", "whatsapp_templates", ["hospital_id"], unique=False)

        # Convert old global unique ix_whatsapp_templates_template_name to non-unique + composite unique
        old_tpl_ix = indexes.get("ix_whatsapp_templates_template_name")
        if old_tpl_ix and old_tpl_ix.get("unique"):
            op.drop_index("ix_whatsapp_templates_template_name", table_name="whatsapp_templates")
            op.create_index(
                "ix_whatsapp_templates_template_name",
                "whatsapp_templates",
                ["template_name"],
                unique=False,
            )
        elif "ix_whatsapp_templates_template_name" not in indexes:
            op.create_index(
                "ix_whatsapp_templates_template_name",
                "whatsapp_templates",
                ["template_name"],
                unique=False,
            )

        if "uq_whatsapp_templates_hosp_name" not in uniques and "uq_whatsapp_templates_hosp_name" not in indexes:
            op.create_unique_constraint(
                "uq_whatsapp_templates_hosp_name",
                "whatsapp_templates",
                ["hospital_id", "template_name"],
            )

        if "hospitals" in existing_tables and not _has_fk(insp, "whatsapp_templates", ["hospital_id"], "hospitals"):
            op.create_foreign_key(
                "fk_whatsapp_templates_hospital_id",
                "whatsapp_templates",
                "hospitals",
                ["hospital_id"],
                ["id"],
                ondelete="SET NULL",
            )

    # 4. Additive column on whatsapp_campaigns
    if "whatsapp_campaigns" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("whatsapp_campaigns")}
        indexes = {ix["name"] for ix in insp.get_indexes("whatsapp_campaigns")}
        if "hospital_id" not in cols:
            op.add_column("whatsapp_campaigns", sa.Column("hospital_id", sa.Integer(), nullable=True))
        if "ix_whatsapp_campaigns_hospital_id" not in indexes:
            op.create_index("ix_whatsapp_campaigns_hospital_id", "whatsapp_campaigns", ["hospital_id"], unique=False)
        if "hospitals" in existing_tables and not _has_fk(insp, "whatsapp_campaigns", ["hospital_id"], "hospitals"):
            op.create_foreign_key(
                "fk_whatsapp_campaigns_hospital_id",
                "whatsapp_campaigns",
                "hospitals",
                ["hospital_id"],
                ["id"],
                ondelete="SET NULL",
            )

    # 5. Additive columns on message_deliveries
    if "message_deliveries" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("message_deliveries")}
        indexes = {ix["name"] for ix in insp.get_indexes("message_deliveries")}
        if "provider" not in cols:
            op.add_column("message_deliveries", sa.Column("provider", sa.String(length=30), nullable=True))
        if "webhook_event_key" not in cols:
            op.add_column("message_deliveries", sa.Column("webhook_event_key", sa.String(length=128), nullable=True))
        if "ix_message_deliveries_webhook_event_key" not in indexes:
            op.create_index(
                "ix_message_deliveries_webhook_event_key",
                "message_deliveries",
                ["webhook_event_key"],
                unique=True,
            )


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "message_deliveries" in existing_tables:
        indexes = {ix["name"] for ix in insp.get_indexes("message_deliveries")}
        cols = {c["name"] for c in insp.get_columns("message_deliveries")}
        if "ix_message_deliveries_webhook_event_key" in indexes:
            op.drop_index("ix_message_deliveries_webhook_event_key", table_name="message_deliveries")
        if "webhook_event_key" in cols:
            op.drop_column("message_deliveries", "webhook_event_key")
        if "provider" in cols:
            op.drop_column("message_deliveries", "provider")

    if "whatsapp_campaigns" in existing_tables:
        for fk in insp.get_foreign_keys("whatsapp_campaigns"):
            if fk.get("name") == "fk_whatsapp_campaigns_hospital_id":
                op.drop_constraint("fk_whatsapp_campaigns_hospital_id", "whatsapp_campaigns", type_="foreignkey")
        indexes = {ix["name"] for ix in insp.get_indexes("whatsapp_campaigns")}
        cols = {c["name"] for c in insp.get_columns("whatsapp_campaigns")}
        if "ix_whatsapp_campaigns_hospital_id" in indexes:
            op.drop_index("ix_whatsapp_campaigns_hospital_id", table_name="whatsapp_campaigns")
        if "hospital_id" in cols:
            op.drop_column("whatsapp_campaigns", "hospital_id")

    if "whatsapp_templates" in existing_tables:
        for fk in insp.get_foreign_keys("whatsapp_templates"):
            if fk.get("name") == "fk_whatsapp_templates_hospital_id":
                op.drop_constraint("fk_whatsapp_templates_hospital_id", "whatsapp_templates", type_="foreignkey")
        uniques = {uc["name"] for uc in insp.get_unique_constraints("whatsapp_templates")}
        indexes = {ix["name"]: ix for ix in insp.get_indexes("whatsapp_templates")}
        cols = {c["name"] for c in insp.get_columns("whatsapp_templates")}
        if "uq_whatsapp_templates_hosp_name" in uniques or "uq_whatsapp_templates_hosp_name" in indexes:
            try:
                op.drop_constraint("uq_whatsapp_templates_hosp_name", "whatsapp_templates", type_="unique")
            except Exception:
                op.drop_index("uq_whatsapp_templates_hosp_name", table_name="whatsapp_templates")
        if "ix_whatsapp_templates_hospital_id" in indexes:
            op.drop_index("ix_whatsapp_templates_hospital_id", table_name="whatsapp_templates")
        for col in ("provider_template_id", "approval_status", "hospital_id"):
            if col in cols:
                op.drop_column("whatsapp_templates", col)

    if "whatsapp_messages" in existing_tables:
        for fk in insp.get_foreign_keys("whatsapp_messages"):
            if fk.get("name") == "fk_whatsapp_messages_hospital_id":
                op.drop_constraint("fk_whatsapp_messages_hospital_id", "whatsapp_messages", type_="foreignkey")
        indexes = {ix["name"] for ix in insp.get_indexes("whatsapp_messages")}
        cols = {c["name"] for c in insp.get_columns("whatsapp_messages")}
        for ix in ("ix_whatsapp_messages_idempotency_key", "ix_whatsapp_messages_provider", "ix_whatsapp_messages_hospital_id"):
            if ix in indexes:
                op.drop_index(ix, table_name="whatsapp_messages")
        for col in ("error_code", "idempotency_key", "provider", "template_params", "template_language", "hospital_id"):
            if col in cols:
                op.drop_column("whatsapp_messages", col)

    if "hospital_whatsapp_configs" in existing_tables:
        op.drop_table("hospital_whatsapp_configs")
