"""add_nabh_accreditation_to_hospitals

Revision ID: c7d8e9f0a1b2
Revises: 9f8e7d6c5b4a
Create Date: 2026-11-28 22:45:00.000000

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


revision: str = 'c7d8e9f0a1b2'
down_revision: Union[str, None] = '9f8e7d6c5b4a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _get_existing_columns(table_name: str) -> set[str] | None:
    if context.is_offline_mode():
        return None
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    return {c['name'] for c in inspector.get_columns(table_name)}


def upgrade() -> None:
    hosp_cols = _get_existing_columns('hospitals')
    if hosp_cols is None or 'is_nabh_accredited' not in hosp_cols:
        op.add_column(
            'hospitals',
            sa.Column('is_nabh_accredited', sa.Boolean(), nullable=False, server_default='0'),
        )
    if hosp_cols is None or 'accreditation_logo_path' not in hosp_cols:
        op.add_column(
            'hospitals',
            sa.Column('accreditation_logo_path', sa.String(length=500), nullable=True),
        )

    pat_cols = _get_existing_columns('patients')
    if pat_cols is None or 'personal_history' not in pat_cols:
        op.add_column('patients', sa.Column('personal_history', sa.Text(), nullable=True))
    if pat_cols is None or 'family_history' not in pat_cols:
        op.add_column('patients', sa.Column('family_history', sa.Text(), nullable=True))


def downgrade() -> None:
    pat_cols = _get_existing_columns('patients')
    if pat_cols is None or 'family_history' in pat_cols:
        op.drop_column('patients', 'family_history')
    if pat_cols is None or 'personal_history' in pat_cols:
        op.drop_column('patients', 'personal_history')

    hosp_cols = _get_existing_columns('hospitals')
    if hosp_cols is None or 'accreditation_logo_path' in hosp_cols:
        op.drop_column('hospitals', 'accreditation_logo_path')
    if hosp_cols is None or 'is_nabh_accredited' in hosp_cols:
        op.drop_column('hospitals', 'is_nabh_accredited')
