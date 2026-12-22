"""merge main nurse_settings ocr and meta whatsapp heads

Revision ID: b1e38976b5d8
Revises: 6e7934c43137, 9c4e7a2b5d10, a7c9e2f1b4d8
Create Date: 2026-12-22 11:35:17.057151

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa



revision: str = 'b1e38976b5d8'
down_revision: Union[str, None] = ('6e7934c43137', '9c4e7a2b5d10', 'a7c9e2f1b4d8')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
