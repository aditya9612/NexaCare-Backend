"""phase4_offline_sync_hardening

Revision ID: d5e8b1c3f2a1
Revises: c4f7a9d2e1b0
Create Date: 2026-12-08 13:05:00.000000

"""
import os
from typing import List, Optional, Sequence, Set, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


revision: str = 'd5e8b1c3f2a1'
down_revision: Union[str, None] = 'c4f7a9d2e1b0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _build_schema_helpers(conn, is_offline: bool):
    """Builds fail-closed schema inspection helpers for online migrations.

    In offline (--sql) mode, returns deterministic False/True predicates so DDL compiles
    cleanly without a live database connection. In online mode, any inspection error
    propagates immediately rather than being converted into None.
    """
    if is_offline:
        inspector = None
        tables: Optional[Set[str]] = None
    else:
        inspector = Inspector.from_engine(conn)
        if inspector is None:
            raise RuntimeError("Schema inspection failed: Inspector.from_engine returned None.")
        tables = set(inspector.get_table_names())

    def _require_online_inspector() -> Inspector:
        if inspector is None or tables is None:
            raise RuntimeError("Online schema inspection is unavailable; failing closed.")
        return inspector

    def table_exists(name: str) -> bool:
        if is_offline:
            return False
        _require_online_inspector()
        assert tables is not None
        return name in tables

    def column_exists(table: str, col: str) -> bool:
        if is_offline:
            return False
        insp = _require_online_inspector()
        cols = {c['name'] for c in insp.get_columns(table)}
        return col in cols

    def index_exists(table: str, index_name: str, cols: Optional[List[str]] = None) -> bool:
        if is_offline:
            return False
        insp = _require_online_inspector()
        for idx in insp.get_indexes(table):
            if idx.get('name') == index_name:
                return True
            if cols and idx.get('column_names') == cols:
                return True
        return False

    def find_fk_name(
        table: str,
        fk_name: str,
        local_cols: List[str],
        ref_table: str,
        ref_cols: List[str],
    ) -> Optional[str]:
        if is_offline:
            return None
        insp = _require_online_inspector()
        for fk in insp.get_foreign_keys(table):
            if fk.get('name') == fk_name:
                return fk_name
            if (
                fk.get('referred_table') == ref_table
                and fk.get('constrained_columns') == local_cols
                and fk.get('referred_columns') == ref_cols
            ):
                return fk.get('name')
        return None

    def unique_exists(table: str, uq_name: str, cols: Optional[List[str]] = None) -> bool:
        if is_offline:
            return False
        insp = _require_online_inspector()
        for uq in insp.get_unique_constraints(table):
            if uq.get('name') == uq_name:
                return True
            if cols and uq.get('column_names') == cols:
                return True
        for idx in insp.get_indexes(table):
            if idx.get('unique') and (idx.get('name') == uq_name or (cols and idx.get('column_names') == cols)):
                return True
        return False

    return table_exists, column_exists, index_exists, find_fk_name, unique_exists


def upgrade() -> None:
    conn = op.get_bind()
    is_offline = context.is_offline_mode()
    table_exists, column_exists, index_exists, find_fk_name, unique_exists = _build_schema_helpers(
        conn, is_offline
    )

    # 1. Additive columns & foreign keys on sync_devices (checked independently)
    if is_offline or table_exists('sync_devices'):
        if is_offline or not column_exists('sync_devices', 'assigned_user_id'):
            op.add_column('sync_devices', sa.Column('assigned_user_id', sa.Integer(), nullable=True))
        if is_offline or not find_fk_name('sync_devices', 'fk_sync_devices_assigned_user', ['assigned_user_id'], 'users', ['id']):
            op.create_foreign_key(
                'fk_sync_devices_assigned_user',
                'sync_devices',
                'users',
                ['assigned_user_id'],
                ['id'],
                ondelete='SET NULL',
            )

        if is_offline or not column_exists('sync_devices', 'revoked_by_user_id'):
            op.add_column('sync_devices', sa.Column('revoked_by_user_id', sa.Integer(), nullable=True))
        if is_offline or not find_fk_name('sync_devices', 'fk_sync_devices_revoked_user', ['revoked_by_user_id'], 'users', ['id']):
            op.create_foreign_key(
                'fk_sync_devices_revoked_user',
                'sync_devices',
                'users',
                ['revoked_by_user_id'],
                ['id'],
                ondelete='SET NULL',
            )

        if is_offline or not column_exists('sync_devices', 'revoked_at'):
            op.add_column('sync_devices', sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True))
        if is_offline or not column_exists('sync_devices', 'revocation_reason'):
            op.add_column('sync_devices', sa.Column('revocation_reason', sa.String(length=255), nullable=True))

    # 2. Additive columns on sync_idempotency_log (atomic claiming & fencing)
    if is_offline or table_exists('sync_idempotency_log'):
        if is_offline or not column_exists('sync_idempotency_log', 'claim_token'):
            op.add_column('sync_idempotency_log', sa.Column('claim_token', sa.String(length=64), nullable=True))
        if is_offline or not column_exists('sync_idempotency_log', 'attempt_count'):
            op.add_column(
                'sync_idempotency_log',
                sa.Column('attempt_count', sa.Integer(), server_default='1', nullable=False),
            )
        if is_offline or not column_exists('sync_idempotency_log', 'lease_expires_at'):
            op.add_column(
                'sync_idempotency_log',
                sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True),
            )
        if is_offline or not column_exists('sync_idempotency_log', 'updated_at'):
            op.add_column(
                'sync_idempotency_log',
                sa.Column(
                    'updated_at',
                    sa.DateTime(timezone=True),
                    server_default=sa.text('CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'),
                    nullable=False,
                ),
            )

    # 3. Additive columns & indexes on sync_conflicts (checked independently)
    if is_offline or table_exists('sync_conflicts'):
        if is_offline or not column_exists('sync_conflicts', 'entity_type'):
            op.add_column('sync_conflicts', sa.Column('entity_type', sa.String(length=64), nullable=True))
        if is_offline or not index_exists('sync_conflicts', 'ix_sync_conflicts_entity_type', ['entity_type']):
            op.create_index('ix_sync_conflicts_entity_type', 'sync_conflicts', ['entity_type'])

        if is_offline or not column_exists('sync_conflicts', 'entity_id'):
            op.add_column('sync_conflicts', sa.Column('entity_id', sa.BigInteger(), nullable=True))
        if is_offline or not column_exists('sync_conflicts', 'original_server_version'):
            op.add_column('sync_conflicts', sa.Column('original_server_version', sa.Integer(), nullable=True))
        if is_offline or not column_exists('sync_conflicts', 'incoming_client_version'):
            op.add_column('sync_conflicts', sa.Column('incoming_client_version', sa.Integer(), nullable=True))
        if is_offline or not column_exists('sync_conflicts', 'payload_hash'):
            op.add_column('sync_conflicts', sa.Column('payload_hash', sa.String(length=64), nullable=True))
        if is_offline or not column_exists('sync_conflicts', 'resolution_strategy'):
            op.add_column('sync_conflicts', sa.Column('resolution_strategy', sa.String(length=32), nullable=True))
        if is_offline or not column_exists('sync_conflicts', 'resolved_payload'):
            op.add_column('sync_conflicts', sa.Column('resolved_payload', sa.JSON(), nullable=True))
        if is_offline or not column_exists('sync_conflicts', 'updated_at'):
            op.add_column(
                'sync_conflicts',
                sa.Column(
                    'updated_at',
                    sa.DateTime(timezone=True),
                    server_default=sa.text('CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'),
                    nullable=False,
                ),
            )

    # 4. Dedicated auditable triage persistence table (partial-apply safe)
    if is_offline or not table_exists('sync_triage_assessments'):
        op.create_table(
            'sync_triage_assessments',
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('patient_id', sa.Integer(), nullable=False),
            sa.Column('appointment_id', sa.Integer(), nullable=True),
            sa.Column('recorded_by_user_id', sa.Integer(), nullable=False),
            sa.Column('device_id', sa.String(length=64), nullable=False),
            sa.Column('triage_level', sa.Integer(), nullable=False),
            sa.Column('gcs_score', sa.Integer(), nullable=True),
            sa.Column('pain_score', sa.Integer(), nullable=True),
            sa.Column('chief_complaint', sa.Text(), nullable=False),
            sa.Column('assessment_notes', sa.Text(), nullable=True),
            sa.Column('measured_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('sync_op_id', sa.String(length=64), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['patient_id'], ['patients.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['appointment_id'], ['appointments.id'], ondelete='SET NULL'),
            sa.ForeignKeyConstraint(['recorded_by_user_id'], ['users.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('sync_op_id', name='uq_sync_triage_sync_op_id'),
        )
        op.create_index('ix_sync_triage_hospital_patient', 'sync_triage_assessments', ['hospital_id', 'patient_id'])
        op.create_index('ix_sync_triage_level', 'sync_triage_assessments', ['hospital_id', 'triage_level'])
    else:
        if not unique_exists('sync_triage_assessments', 'uq_sync_triage_sync_op_id', ['sync_op_id']):
            op.create_unique_constraint('uq_sync_triage_sync_op_id', 'sync_triage_assessments', ['sync_op_id'])
        if not index_exists('sync_triage_assessments', 'ix_sync_triage_hospital_patient', ['hospital_id', 'patient_id']):
            op.create_index('ix_sync_triage_hospital_patient', 'sync_triage_assessments', ['hospital_id', 'patient_id'])
        if not index_exists('sync_triage_assessments', 'ix_sync_triage_level', ['hospital_id', 'triage_level']):
            op.create_index('ix_sync_triage_level', 'sync_triage_assessments', ['hospital_id', 'triage_level'])

    # 5. Ensure quarantined-by-default DB server_default & additive verification provenance
    if is_offline or table_exists('sync_attachments'):
        if is_offline or column_exists('sync_attachments', 'is_verified'):
            op.alter_column(
                'sync_attachments',
                'is_verified',
                existing_type=sa.Boolean(),
                server_default=sa.text('0'),
                existing_nullable=False,
                nullable=False,
            )
        if is_offline or not column_exists('sync_attachments', 'verification_status'):
            op.add_column(
                'sync_attachments',
                sa.Column('verification_status', sa.String(length=32), nullable=True),
            )
        if is_offline or not column_exists('sync_attachments', 'verified_at'):
            op.add_column(
                'sync_attachments',
                sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
            )


def downgrade() -> None:
    """Reverts Phase 4 additive schema objects cleanly and fail-closed.

    EXPLICIT DESTRUCTIVE OPERATIONS INVENTORY:
    1. Drops table 'sync_triage_assessments' (destructive to offline triage rows).
    2. Drops Phase 4 columns on 'sync_conflicts' ('updated_at', 'resolved_payload',
       'resolution_strategy', 'payload_hash', 'incoming_client_version',
       'original_server_version', 'entity_id', 'entity_type').
    3. Drops Phase 4 columns on 'sync_idempotency_log' ('updated_at', 'lease_expires_at',
       'attempt_count', 'claim_token').
    4. Drops Phase 4 columns & FKs on 'sync_devices' ('revocation_reason', 'revoked_at',
       'revoked_by_user_id', 'assigned_user_id').

    Online Safety Rule: Refuses to drop 'sync_triage_assessments' if synchronized rows exist
    unless ALLOW_DESTRUCTIVE_SYNC_DOWNGRADE=1 or `-x allow_destructive_downgrade=true` is set.
    """
    conn = op.get_bind()
    is_offline = context.is_offline_mode()
    table_exists, column_exists, index_exists, find_fk_name, _ = _build_schema_helpers(
        conn, is_offline
    )

    x_args = context.get_x_argument(as_dictionary=True)
    allow_destructive = (
        os.getenv("ALLOW_DESTRUCTIVE_SYNC_DOWNGRADE", "").strip().lower() in ("1", "true", "yes")
        or str(x_args.get("allow_destructive_downgrade", "")).strip().lower() in ("1", "true", "yes")
    )

    if is_offline or table_exists('sync_attachments'):
        if is_offline or column_exists('sync_attachments', 'verified_at'):
            op.drop_column('sync_attachments', 'verified_at')
        if is_offline or column_exists('sync_attachments', 'verification_status'):
            op.drop_column('sync_attachments', 'verification_status')
        if is_offline or column_exists('sync_attachments', 'is_verified'):
            op.alter_column(
                'sync_attachments',
                'is_verified',
                existing_type=sa.Boolean(),
                server_default=sa.text('0'),
                existing_nullable=False,
                nullable=False,
            )

    if is_offline or table_exists('sync_triage_assessments'):
        if not is_offline and not allow_destructive:
            has_rows = conn.execute(sa.text("SELECT 1 FROM sync_triage_assessments LIMIT 1")).scalar()
            if has_rows is not None:
                raise RuntimeError(
                    "DESTRUCTIVE DOWNGRADE BLOCKED: 'sync_triage_assessments' contains synchronized clinical data. "
                    "Back up data first and pass ALLOW_DESTRUCTIVE_SYNC_DOWNGRADE=1 or -x allow_destructive_downgrade=true."
                )
        if not is_offline:
            if index_exists('sync_triage_assessments', 'ix_sync_triage_level', ['hospital_id', 'triage_level']):
                op.drop_index('ix_sync_triage_level', table_name='sync_triage_assessments')
            if index_exists('sync_triage_assessments', 'ix_sync_triage_hospital_patient', ['hospital_id', 'patient_id']):
                op.drop_index('ix_sync_triage_hospital_patient', table_name='sync_triage_assessments')
        op.drop_table('sync_triage_assessments')

    if is_offline or table_exists('sync_conflicts'):
        for col in [
            'updated_at',
            'resolved_payload',
            'resolution_strategy',
            'payload_hash',
            'incoming_client_version',
            'original_server_version',
            'entity_id',
        ]:
            if is_offline or column_exists('sync_conflicts', col):
                op.drop_column('sync_conflicts', col)
        if is_offline or index_exists('sync_conflicts', 'ix_sync_conflicts_entity_type', ['entity_type']):
            op.drop_index('ix_sync_conflicts_entity_type', table_name='sync_conflicts')
        if is_offline or column_exists('sync_conflicts', 'entity_type'):
            op.drop_column('sync_conflicts', 'entity_type')

    if is_offline or table_exists('sync_idempotency_log'):
        for col in ['updated_at', 'lease_expires_at', 'attempt_count', 'claim_token']:
            if is_offline or column_exists('sync_idempotency_log', col):
                op.drop_column('sync_idempotency_log', col)

    if is_offline or table_exists('sync_devices'):
        if is_offline or column_exists('sync_devices', 'revocation_reason'):
            op.drop_column('sync_devices', 'revocation_reason')
        if is_offline or column_exists('sync_devices', 'revoked_at'):
            op.drop_column('sync_devices', 'revoked_at')

        revoked_fk = 'fk_sync_devices_revoked_user' if is_offline else find_fk_name(
            'sync_devices', 'fk_sync_devices_revoked_user', ['revoked_by_user_id'], 'users', ['id']
        )
        if revoked_fk:
            op.drop_constraint(revoked_fk, 'sync_devices', type_='foreignkey')
        if is_offline or column_exists('sync_devices', 'revoked_by_user_id'):
            op.drop_column('sync_devices', 'revoked_by_user_id')

        assigned_fk = 'fk_sync_devices_assigned_user' if is_offline else find_fk_name(
            'sync_devices', 'fk_sync_devices_assigned_user', ['assigned_user_id'], 'users', ['id']
        )
        if assigned_fk:
            op.drop_constraint(assigned_fk, 'sync_devices', type_='foreignkey')
        if is_offline or column_exists('sync_devices', 'assigned_user_id'):
            op.drop_column('sync_devices', 'assigned_user_id')
