"""upgrade_subscription_saas_module

Revision ID: f3a9b7c1d2e4
Revises: e9f1a2b3c4d5
Create Date: 2026-12-14 13:50:00.000000

"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


revision: str = "f3a9b7c1d2e4"
down_revision: Union[str, None] = "e9f1a2b3c4d5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")


def _safe_drop_fk_by_columns(table_name: str, cols: set[str], insp: Inspector) -> None:
    for fk in insp.get_foreign_keys(table_name):
        if set(fk.get("constrained_columns") or []) == cols and fk.get("name"):
            op.drop_constraint(fk["name"], table_name, type_="foreignkey")


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    # 1. subscription_plans upgrades
    if "subscription_plans" in existing_tables:
        plan_cols = {c["name"] for c in insp.get_columns("subscription_plans")}
        op.alter_column(
            "subscription_plans",
            "price",
            existing_type=sa.Float(),
            type_=sa.Numeric(12, 2),
            existing_nullable=False,
            nullable=False,
            server_default="0.00",
        )
        if "billing_cycle" not in plan_cols:
            op.add_column(
                "subscription_plans",
                sa.Column("billing_cycle", sa.String(length=20), nullable=False, server_default="MONTHLY"),
            )

    # 2. subscriptions upgrades (safe hospital_id restoration & RESTRICT FKs)
    if "subscriptions" in existing_tables:
        sub_cols = {c["name"] for c in insp.get_columns("subscriptions")}
        if "hospital_id" not in sub_cols:
            op.add_column("subscriptions", sa.Column("hospital_id", sa.Integer(), nullable=True))

        # Attempt deterministic backfill ONLY from audit_logs -> users without guessing
        if "audit_logs" in existing_tables and "users" in existing_tables:
            audit_cols = {c["name"] for c in insp.get_columns("audit_logs")}
            entity_col = "resource" if "resource" in audit_cols else ("table_name" if "table_name" in audit_cols else None)
            if entity_col and "resource_id" in audit_cols:
                has_hosp_col = "hospital_id" in audit_cols
                has_user_col = "user_id" in audit_cols
                if has_hosp_col and has_user_col:
                    hosp_expr = "COALESCE(a.hospital_id, u.hospital_id)"
                    join_clause = "LEFT JOIN users u ON a.user_id = u.id"
                elif has_hosp_col:
                    hosp_expr = "a.hospital_id"
                    join_clause = ""
                elif has_user_col:
                    hosp_expr = "u.hospital_id"
                    join_clause = "JOIN users u ON a.user_id = u.id"
                else:
                    hosp_expr = None
                    join_clause = ""

                if hosp_expr:
                    conn.execute(
                        sa.text(
                            f"""
                            UPDATE subscriptions s
                            JOIN (
                                SELECT CAST(a.resource_id AS UNSIGNED) AS sub_id, MIN({hosp_expr}) AS hosp_id
                                FROM audit_logs a
                                {join_clause}
                                WHERE a.{entity_col} = 'subscriptions'
                                  AND a.resource_id REGEXP '^[0-9]+$'
                                  AND {hosp_expr} IS NOT NULL
                                GROUP BY CAST(a.resource_id AS UNSIGNED)
                                HAVING COUNT(DISTINCT {hosp_expr}) = 1
                            ) m ON m.sub_id = s.id
                            SET s.hospital_id = m.hosp_id
                            WHERE s.hospital_id IS NULL
                            """
                        )
                    )

        unmapped_count = conn.execute(
            sa.text("SELECT COUNT(*) FROM subscriptions WHERE hospital_id IS NULL")
        ).scalar() or 0
        if unmapped_count > 0:
            logger.warning(
                "Leaving %s legacy subscription row(s) with hospital_id=NULL rather than guessing.",
                unmapped_count,
            )

        # Refresh inspector after potential column additions
        insp = sa.inspect(conn)
        sub_indexes = {idx["name"] for idx in insp.get_indexes("subscriptions")}
        if "ix_subscriptions_hospital_id" not in sub_indexes:
            op.create_index("ix_subscriptions_hospital_id", "subscriptions", ["hospital_id"], unique=False)

        # Replace CASCADE / duplicate FKs on hospital_id and plan_id with safe RESTRICT policies
        _safe_drop_fk_by_columns("subscriptions", {"hospital_id"}, insp)
        _safe_drop_fk_by_columns("subscriptions", {"plan_id"}, insp)

        op.create_foreign_key(
            "fk_subscriptions_hospital_id_restrict",
            "subscriptions",
            "hospitals",
            ["hospital_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.create_foreign_key(
            "fk_subscriptions_plan_id_restrict",
            "subscriptions",
            "subscription_plans",
            ["plan_id"],
            ["id"],
            ondelete="RESTRICT",
        )

        op.alter_column(
            "subscriptions",
            "price_paid",
            existing_type=sa.Float(),
            type_=sa.Numeric(12, 2),
            existing_nullable=False,
            nullable=False,
            server_default="0.00",
        )

        sub_cols = {c["name"] for c in insp.get_columns("subscriptions")}
        if "trial_end_date" not in sub_cols:
            op.add_column("subscriptions", sa.Column("trial_end_date", sa.DateTime(), nullable=True))
        if "billing_cycle" not in sub_cols:
            op.add_column(
                "subscriptions",
                sa.Column("billing_cycle", sa.String(length=20), nullable=False, server_default="MONTHLY"),
            )
        if "auto_renew" not in sub_cols:
            op.add_column(
                "subscriptions",
                sa.Column("auto_renew", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            )
        if "cancelled_at" not in sub_cols:
            op.add_column("subscriptions", sa.Column("cancelled_at", sa.DateTime(), nullable=True))
        if "cancel_at_period_end" not in sub_cols:
            op.add_column(
                "subscriptions",
                sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            )

        conn.execute(sa.text("UPDATE subscriptions SET status = UPPER(status) WHERE status IS NOT NULL"))

        insp = sa.inspect(conn)
        sub_indexes = {idx["name"] for idx in insp.get_indexes("subscriptions")}
        if "ix_subscriptions_hospital_status" not in sub_indexes:
            op.create_index(
                "ix_subscriptions_hospital_status",
                "subscriptions",
                ["hospital_id", "status"],
                unique=False,
            )

    # 3. subscription_payments table
    if "subscription_payments" not in existing_tables:
        op.create_table(
            "subscription_payments",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("subscription_id", sa.Integer(), nullable=False),
            sa.Column("hospital_id", sa.Integer(), nullable=False),
            sa.Column("amount", sa.Numeric(12, 2), nullable=False),
            sa.Column("payment_gateway", sa.String(length=50), nullable=False),
            sa.Column("gateway_order_id", sa.String(length=100), nullable=True),
            sa.Column("transaction_id", sa.String(length=100), nullable=True),
            sa.Column("gateway_event_id", sa.String(length=100), nullable=True),
            sa.Column("idempotency_key", sa.String(length=120), nullable=True),
            sa.Column("payment_status", sa.String(length=30), nullable=False, server_default="PENDING"),
            sa.Column("paid_at", sa.DateTime(), nullable=True),
            sa.Column("invoice_number", sa.String(length=100), nullable=False),
            sa.Column("failure_reason", sa.String(length=255), nullable=True),
            sa.Column("gateway_payload", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"], ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["hospital_id"], ["hospitals.id"], ondelete="RESTRICT"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("idempotency_key", name="uq_subscription_payments_idempotency_key"),
            sa.UniqueConstraint("invoice_number", name="uq_subscription_payments_invoice_number"),
        )
        op.create_index("ix_subscription_payments_id", "subscription_payments", ["id"], unique=False)
        op.create_index(
            "ix_subscription_payments_subscription_id", "subscription_payments", ["subscription_id"], unique=False
        )
        op.create_index("ix_subscription_payments_hospital_id", "subscription_payments", ["hospital_id"], unique=False)
        op.create_index(
            "ix_subscription_payments_gateway_order_id", "subscription_payments", ["gateway_order_id"], unique=False
        )
        op.create_index(
            "ix_subscription_payments_transaction_id", "subscription_payments", ["transaction_id"], unique=False
        )
        op.create_index(
            "ix_subscription_payments_payment_status", "subscription_payments", ["payment_status"], unique=False
        )


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "subscription_payments" in existing_tables:
        op.drop_table("subscription_payments")

    if "subscriptions" in existing_tables:
        insp = sa.inspect(conn)
        sub_indexes = {idx["name"] for idx in insp.get_indexes("subscriptions")}
        if "ix_subscriptions_hospital_status" in sub_indexes:
            op.drop_index("ix_subscriptions_hospital_status", table_name="subscriptions")

        sub_cols = {c["name"] for c in insp.get_columns("subscriptions")}
        for col in ("cancel_at_period_end", "cancelled_at", "auto_renew", "billing_cycle", "trial_end_date"):
            if col in sub_cols:
                op.drop_column("subscriptions", col)

        op.alter_column(
            "subscriptions",
            "price_paid",
            existing_type=sa.Numeric(12, 2),
            type_=sa.Float(),
            existing_nullable=False,
            nullable=False,
        )

    if "subscription_plans" in existing_tables:
        plan_cols = {c["name"] for c in insp.get_columns("subscription_plans")}
        if "billing_cycle" in plan_cols:
            op.drop_column("subscription_plans", "billing_cycle")
        op.alter_column(
            "subscription_plans",
            "price",
            existing_type=sa.Numeric(12, 2),
            type_=sa.Float(),
            existing_nullable=False,
            nullable=False,
        )
