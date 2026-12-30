"""merge_offline_sync_heads_and_reconcile

Merge revision uniting the active branch head ('9c4e7a2b5d10') and the Offline
Sync Phase 4 head ('d5e8b1c3f2a1'), plus idempotent schema reconciliation for
model-to-migration drift and adjusted attendance timestamp support.

Revision ID: e6f9c2d4a3b2
Revises: 9c4e7a2b5d10, d5e8b1c3f2a1
Create Date: 2026-12-23 13:35:00.000000
"""
from typing import List, Optional, Sequence, Set, Tuple, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


revision: str = 'e6f9c2d4a3b2'
down_revision: Union[str, Tuple[str, ...], None] = ('9c4e7a2b5d10', 'd5e8b1c3f2a1')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _build_helpers(conn, is_offline: bool):
    if is_offline:
        inspector = None
        tables: Optional[Set[str]] = None
    else:
        inspector = Inspector.from_engine(conn)
        if inspector is None:
            raise RuntimeError("Schema inspection failed: Inspector.from_engine returned None.")
        tables = set(inspector.get_table_names())

    def _require() -> Inspector:
        if inspector is None or tables is None:
            raise RuntimeError("Online schema inspection is unavailable; failing closed.")
        return inspector

    def table_exists(name: str) -> bool:
        if is_offline:
            return False
        _require()
        assert tables is not None
        return name in tables

    def column_exists(table: str, col: str) -> bool:
        if is_offline:
            return False
        insp = _require()
        return col in {c['name'] for c in insp.get_columns(table)}

    def index_exists(table: str, name: str, cols: Optional[List[str]] = None) -> bool:
        if is_offline:
            return False
        insp = _require()
        for idx in insp.get_indexes(table):
            if idx.get('name') == name:
                return True
            if cols and idx.get('column_names') == cols:
                return True
        return False

    def unique_exists(table: str, name: str, cols: Optional[List[str]] = None) -> bool:
        if is_offline:
            return False
        insp = _require()
        for uq in insp.get_unique_constraints(table):
            if uq.get('name') == name:
                return True
            if cols and uq.get('column_names') == cols:
                return True
        for idx in insp.get_indexes(table):
            if idx.get('unique') and (idx.get('name') == name or (cols and idx.get('column_names') == cols)):
                return True
        return False

    return table_exists, column_exists, index_exists, unique_exists


def upgrade() -> None:
    conn = op.get_bind()
    is_offline = context.is_offline_mode()
    table_exists, column_exists, index_exists, unique_exists = _build_helpers(conn, is_offline)

    # 1. Reconcile clinical_records unique constraint & indexes
    if is_offline or table_exists('clinical_records'):
        if is_offline or (
            column_exists('clinical_records', 'sync_op_id')
            and not unique_exists('clinical_records', 'uq_clinical_records_sync_op_id', ['sync_op_id'])
        ):
            if not is_offline:
                dup = conn.execute(
                    sa.text(
                        "SELECT sync_op_id FROM clinical_records "
                        "WHERE sync_op_id IS NOT NULL "
                        "GROUP BY sync_op_id HAVING COUNT(*) > 1 LIMIT 1"
                    )
                ).scalar()
                if dup is not None:
                    raise RuntimeError(
                        f"Cannot add unique constraint uq_clinical_records_sync_op_id: "
                        f"duplicate non-null sync_op_id detected ({dup})."
                    )
            op.create_unique_constraint(
                'uq_clinical_records_sync_op_id', 'clinical_records', ['sync_op_id']
            )
        if is_offline or (
            column_exists('clinical_records', 'is_draft')
            and not index_exists('clinical_records', 'ix_clinical_records_is_draft', ['is_draft'])
        ):
            op.create_index('ix_clinical_records_is_draft', 'clinical_records', ['is_draft'])
        if is_offline or (
            column_exists('clinical_records', 'is_finalized')
            and not index_exists('clinical_records', 'ix_clinical_records_is_finalized', ['is_finalized'])
        ):
            op.create_index('ix_clinical_records_is_finalized', 'clinical_records', ['is_finalized'])

    # 2. Reconcile patients provisional indexes
    if is_offline or table_exists('patients'):
        if is_offline or (
            column_exists('patients', 'is_provisional')
            and not index_exists('patients', 'ix_patients_is_provisional', ['is_provisional'])
        ):
            op.create_index('ix_patients_is_provisional', 'patients', ['is_provisional'])
        if is_offline or (
            column_exists('patients', 'registration_status')
            and not index_exists('patients', 'ix_patients_registration_status', ['registration_status'])
        ):
            op.create_index('ix_patients_registration_status', 'patients', ['registration_status'])

    # 3. Additive adjusted_punch_timestamp on nurse_attendance_punches
    # Preserves original punch_timestamp immutably when supervisor selects ADJUSTED.
    if is_offline or table_exists('nurse_attendance_punches'):
        if is_offline or not column_exists('nurse_attendance_punches', 'adjusted_punch_timestamp'):
            op.add_column(
                'nurse_attendance_punches',
                sa.Column('adjusted_punch_timestamp', sa.DateTime(timezone=True), nullable=True),
            )


def downgrade() -> None:
    conn = op.get_bind()
    is_offline = context.is_offline_mode()
    table_exists, column_exists, index_exists, unique_exists = _build_helpers(conn, is_offline)

    if is_offline or table_exists('nurse_attendance_punches'):
        if is_offline or column_exists('nurse_attendance_punches', 'adjusted_punch_timestamp'):
            op.drop_column('nurse_attendance_punches', 'adjusted_punch_timestamp')

    if is_offline or table_exists('patients'):
        if is_offline or index_exists('patients', 'ix_patients_registration_status', ['registration_status']):
            op.drop_index('ix_patients_registration_status', table_name='patients')
        if is_offline or index_exists('patients', 'ix_patients_is_provisional', ['is_provisional']):
            op.drop_index('ix_patients_is_provisional', table_name='patients')

    if is_offline or table_exists('clinical_records'):
        if is_offline or index_exists('clinical_records', 'ix_clinical_records_is_finalized', ['is_finalized']):
            op.drop_index('ix_clinical_records_is_finalized', table_name='clinical_records')
        if is_offline or index_exists('clinical_records', 'ix_clinical_records_is_draft', ['is_draft']):
            op.drop_index('ix_clinical_records_is_draft', table_name='clinical_records')
        if is_offline or unique_exists('clinical_records', 'uq_clinical_records_sync_op_id', ['sync_op_id']):
            op.drop_constraint('uq_clinical_records_sync_op_id', 'clinical_records', type_='unique')
