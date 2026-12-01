"""merge_multiple_heads

Revision ID: 60cb5bb34ef1
Revises: 090c44b9631b, d9a874d7a90b
Create Date: 2026-11-30 15:40:14.560727

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa



revision: str = '60cb5bb34ef1'
down_revision: Union[str, None] = ('090c44b9631b', 'd9a874d7a90b')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
