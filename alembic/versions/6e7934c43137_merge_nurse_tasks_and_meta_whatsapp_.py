"""merge nurse_tasks and meta whatsapp heads

Revision ID: 6e7934c43137
Revises: c9e4a1b7d2f3, d9a4c2e1f8b7
Create Date: 2026-12-18 15:10:57.520649

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa



revision: str = '6e7934c43137'
down_revision: Union[str, None] = ('c9e4a1b7d2f3', 'd9a4c2e1f8b7')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
