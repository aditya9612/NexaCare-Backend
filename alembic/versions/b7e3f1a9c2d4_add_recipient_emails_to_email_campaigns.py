"""add_recipient_emails_to_email_campaigns

Revision ID: b7e3f1a9c2d4
Revises: a4d9e8b2c1f0
Create Date: 2026-12-15 18:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7e3f1a9c2d4"
down_revision: Union[str, None] = "a4d9e8b2c1f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "email_campaigns" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("email_campaigns")}
        if "recipient_emails" not in cols:
            op.add_column(
                "email_campaigns",
                sa.Column("recipient_emails", sa.JSON(), nullable=True),
            )


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    existing_tables = set(insp.get_table_names())

    if "email_campaigns" in existing_tables:
        cols = {c["name"] for c in insp.get_columns("email_campaigns")}
        if "recipient_emails" in cols:
            op.drop_column("email_campaigns", "recipient_emails")
