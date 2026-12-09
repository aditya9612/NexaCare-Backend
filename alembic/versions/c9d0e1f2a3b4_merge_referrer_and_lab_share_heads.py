"""merge referrer and lab report share log heads

Revision ID: c9d0e1f2a3b4
Revises: a9c1d2e3f4b5, b7e3c1a9d402
Create Date: 2026-12-09 16:10:00.000000

"""
from typing import Sequence, Union


revision: str = "c9d0e1f2a3b4"
down_revision: Union[str, tuple[str, ...], None] = ("a9c1d2e3f4b5", "b7e3c1a9d402")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
