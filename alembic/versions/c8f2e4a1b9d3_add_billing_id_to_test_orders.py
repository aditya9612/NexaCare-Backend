"""add_billing_id_to_test_orders

Revision ID: c8f2e4a1b9d3
Revises: b7e3f1a9c2d4
Create Date: 2026-12-15 18:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c8f2e4a1b9d3"
down_revision: Union[str, None] = "b7e3f1a9c2d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "test_orders" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("test_orders")}
        if "billing_id" not in cols:
            op.add_column(
                "test_orders",
                sa.Column("billing_id", sa.Integer(), nullable=True),
            )

        indexes = {ix["name"] for ix in insp.get_indexes("test_orders")}
        if "ix_test_orders_billing_id" not in indexes:
            op.create_index("ix_test_orders_billing_id", "test_orders", ["billing_id"], unique=False)

        if "billings" in existing_tables:
            fks = {fk.get("name") for fk in insp.get_foreign_keys("test_orders")}
            has_billing_fk = any(
                fk.get("referred_table") == "billings" and fk.get("constrained_columns") == ["billing_id"]
                for fk in insp.get_foreign_keys("test_orders")
            )
            if not has_billing_fk and "fk_test_orders_billing_id" not in fks:
                op.create_foreign_key(
                    "fk_test_orders_billing_id",
                    "test_orders",
                    "billings",
                    ["billing_id"],
                    ["id"],
                    ondelete="SET NULL",
                )


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "test_orders" in existing_tables:
        for fk in insp.get_foreign_keys("test_orders"):
            if fk.get("name") == "fk_test_orders_billing_id" or (
                fk.get("referred_table") == "billings" and fk.get("constrained_columns") == ["billing_id"]
            ):
                if fk.get("name"):
                    op.drop_constraint(fk["name"], "test_orders", type_="foreignkey")

        indexes = {ix["name"] for ix in insp.get_indexes("test_orders")}
        if "ix_test_orders_billing_id" in indexes:
            op.drop_index("ix_test_orders_billing_id", table_name="test_orders")

        cols = {c["name"] for c in insp.get_columns("test_orders")}
        if "billing_id" in cols:
            op.drop_column("test_orders", "billing_id")
