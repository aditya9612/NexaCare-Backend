"""create_offline_sync_tables_and_columns

Revision ID: c4f7a9d2e1b0
Revises: 8fb192931475
Create Date: 2026-11-23 10:40:00.000000

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


revision: str = 'c4f7a9d2e1b0'
down_revision: Union[str, None] = '8fb192931475'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    is_offline = context.is_offline_mode()
    if is_offline:
        inspector = None
        tables = None
    else:
        inspector = Inspector.from_engine(conn)
        tables = set(inspector.get_table_names())

    def should_create_table(name: str) -> bool:
        if is_offline:
            return True
        assert tables is not None
        return name not in tables

    def base_table_exists(name: str) -> bool:
        if is_offline:
            return True
        assert tables is not None
        return name in tables

    def column_exists(table: str, col: str) -> bool:
        if is_offline:
            return False
        assert inspector is not None
        cols = [c['name'] for c in inspector.get_columns(table)]
        return col in cols

    # 1. sync_devices
    if should_create_table('sync_devices'):
        op.create_table(
            'sync_devices',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('device_id', sa.String(length=64), nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('registered_by_user_id', sa.Integer(), nullable=False),
            sa.Column('device_name', sa.String(length=128), nullable=False),
            sa.Column('client_app_version', sa.String(length=32), nullable=False),
            sa.Column('public_key_pem', sa.Text(), nullable=True),
            sa.Column('status', sa.String(length=32), server_default='ACTIVE', nullable=False),
            sa.Column('last_sync_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['registered_by_user_id'], ['users.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('device_id', name='uq_sync_devices_device_id')
        )
        op.create_index('ix_sync_devices_hospital_id', 'sync_devices', ['hospital_id'])
        op.create_index('ix_sync_devices_status', 'sync_devices', ['hospital_id', 'status'])

    # 2. sync_tenant_sequences
    if should_create_table('sync_tenant_sequences'):
        op.create_table(
            'sync_tenant_sequences',
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('last_sequence_number', sa.BigInteger(), server_default='0', nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('hospital_id')
        )

    # 3. sync_change_log
    if should_create_table('sync_change_log'):
        op.create_table(
            'sync_change_log',
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('sequence_number', sa.BigInteger(), nullable=False),
            sa.Column('entity_type', sa.String(length=64), nullable=False),
            sa.Column('entity_id', sa.BigInteger(), nullable=False),
            sa.Column('operation_type', sa.String(length=32), nullable=False),
            sa.Column('payload', sa.JSON(), nullable=False),
            sa.Column('payload_hash', sa.String(length=64), nullable=False),
            sa.Column('device_id', sa.String(length=64), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('hospital_id', 'sequence_number', name='uq_sync_change_log_hosp_seq')
        )
        op.create_index('ix_sync_change_log_seq_lookup', 'sync_change_log', ['hospital_id', 'sequence_number'])
        op.create_index('ix_sync_change_log_entity', 'sync_change_log', ['hospital_id', 'entity_type', 'entity_id'])

    # 4. sync_id_mappings
    if should_create_table('sync_id_mappings'):
        op.create_table(
            'sync_id_mappings',
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('entity_type', sa.String(length=64), nullable=False),
            sa.Column('client_uuid', sa.String(length=64), nullable=False),
            sa.Column('server_id', sa.BigInteger(), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('hospital_id', 'entity_type', 'client_uuid', name='uq_sync_id_map_client')
        )
        op.create_index('ix_sync_id_mappings_lookup', 'sync_id_mappings', ['hospital_id', 'entity_type', 'client_uuid'])
        op.create_index('ix_sync_id_mappings_server', 'sync_id_mappings', ['hospital_id', 'entity_type', 'server_id'])

    # 5. sync_idempotency_log
    if should_create_table('sync_idempotency_log'):
        op.create_table(
            'sync_idempotency_log',
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('operation_id', sa.String(length=64), nullable=False),
            sa.Column('device_id', sa.String(length=64), nullable=False),
            sa.Column('operation_type', sa.String(length=64), nullable=False),
            sa.Column('canonical_payload_hash', sa.String(length=64), nullable=False),
            sa.Column('status', sa.String(length=32), nullable=False),
            sa.Column('server_id', sa.BigInteger(), nullable=True),
            sa.Column('response_payload', sa.JSON(), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('hospital_id', 'operation_id', name='uq_sync_idem_op')
        )
        op.create_index('ix_sync_idem_lookup', 'sync_idempotency_log', ['hospital_id', 'operation_id'])

    # 6. sync_conflicts
    if should_create_table('sync_conflicts'):
        op.create_table(
            'sync_conflicts',
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('operation_id', sa.String(length=64), nullable=False),
            sa.Column('device_id', sa.String(length=64), nullable=False),
            sa.Column('conflict_type', sa.String(length=64), nullable=False),
            sa.Column('client_payload', sa.JSON(), nullable=False),
            sa.Column('server_state', sa.JSON(), nullable=True),
            sa.Column('resolution_status', sa.String(length=32), server_default='UNRESOLVED', nullable=False),
            sa.Column('resolved_by_user_id', sa.Integer(), nullable=True),
            sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('notes', sa.Text(), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['resolved_by_user_id'], ['users.id'], ondelete='SET NULL'),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_sync_conflicts_lookup', 'sync_conflicts', ['hospital_id', 'resolution_status'])
        op.create_index('ix_sync_conflicts_op', 'sync_conflicts', ['hospital_id', 'operation_id'])

    # 7. sync_attachments
    if should_create_table('sync_attachments'):
        op.create_table(
            'sync_attachments',
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('attachment_uuid', sa.String(length=64), nullable=False),
            sa.Column('file_name', sa.String(length=255), nullable=False),
            sa.Column('file_path', sa.String(length=512), nullable=False),
            sa.Column('file_size_bytes', sa.BigInteger(), nullable=False),
            sa.Column('mime_type', sa.String(length=128), nullable=False),
            sa.Column('sha256_hash', sa.String(length=64), nullable=False),
            sa.Column('uploaded_by_user_id', sa.Integer(), nullable=False),
            sa.Column('device_id', sa.String(length=64), nullable=False),
            sa.Column('associated_entity_type', sa.String(length=64), nullable=True),
            sa.Column('associated_entity_id', sa.BigInteger(), nullable=True),
            sa.Column('is_verified', sa.Boolean(), server_default='1', nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['uploaded_by_user_id'], ['users.id'], ondelete='RESTRICT'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('hospital_id', 'attachment_uuid', name='uq_sync_att_uuid')
        )
        op.create_index('ix_sync_att_lookup', 'sync_attachments', ['hospital_id', 'attachment_uuid'])
        op.create_index('ix_sync_att_entity', 'sync_attachments', ['hospital_id', 'associated_entity_type', 'associated_entity_id'])

    # 8. nurse_attendance_punches
    if should_create_table('nurse_attendance_punches'):
        op.create_table(
            'nurse_attendance_punches',
            sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('nurse_id', sa.Integer(), nullable=False),
            sa.Column('device_id', sa.String(length=64), nullable=False),
            sa.Column('punch_type', sa.String(length=16), nullable=False),
            sa.Column('punch_timestamp', sa.DateTime(timezone=True), nullable=False),
            sa.Column('client_sync_timestamp', sa.DateTime(timezone=True), nullable=False),
            sa.Column('server_received_timestamp', sa.DateTime(timezone=True), nullable=False),
            sa.Column('clock_drift_seconds', sa.Integer(), server_default='0', nullable=False),
            sa.Column('regularization_status', sa.String(length=32), server_default='PENDING_REGULARIZATION', nullable=False),
            sa.Column('regularized_by_user_id', sa.Integer(), nullable=True),
            sa.Column('regularized_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('remarks', sa.Text(), nullable=True),
            sa.Column('sync_op_id', sa.String(length=64), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['nurse_id'], ['nurses.id'], ondelete='RESTRICT'),
            sa.ForeignKeyConstraint(['regularized_by_user_id'], ['users.id'], ondelete='SET NULL'),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_nurse_att_punch_lookup', 'nurse_attendance_punches', ['hospital_id', 'nurse_id', 'punch_timestamp'])
        op.create_index('ix_nurse_att_punch_status', 'nurse_attendance_punches', ['hospital_id', 'regularization_status'])

    # 9. Additive columns on patients
    if base_table_exists('patients'):
        if not column_exists('patients', 'is_provisional'):
            op.add_column('patients', sa.Column('is_provisional', sa.Boolean(), server_default='0', nullable=False))
        if not column_exists('patients', 'registration_status'):
            op.add_column('patients', sa.Column('registration_status', sa.String(length=50), server_default='FINALIZED', nullable=False))

    # 10. Additive columns on clinical_records
    if base_table_exists('clinical_records'):
        if not column_exists('clinical_records', 'is_draft'):
            op.add_column('clinical_records', sa.Column('is_draft', sa.Boolean(), server_default='0', nullable=False))
        if not column_exists('clinical_records', 'is_finalized'):
            op.add_column('clinical_records', sa.Column('is_finalized', sa.Boolean(), server_default='1', nullable=False))
        if not column_exists('clinical_records', 'signed_by_doctor_id'):
            op.add_column('clinical_records', sa.Column('signed_by_doctor_id', sa.Integer(), nullable=True))
            op.create_foreign_key('fk_clinical_records_signed_doctor', 'clinical_records', 'doctors', ['signed_by_doctor_id'], ['id'], ondelete='SET NULL')
        if not column_exists('clinical_records', 'signed_at'):
            op.add_column('clinical_records', sa.Column('signed_at', sa.DateTime(timezone=True), nullable=True))
        if not column_exists('clinical_records', 'sync_op_id'):
            op.add_column('clinical_records', sa.Column('sync_op_id', sa.String(length=64), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    is_offline = context.is_offline_mode()
    if is_offline:
        inspector = None
        tables = None
    else:
        inspector = Inspector.from_engine(conn)
        tables = set(inspector.get_table_names())

    def should_drop_table(name: str) -> bool:
        if is_offline:
            return True
        assert tables is not None
        return name in tables

    def should_drop_col(table: str, col: str) -> bool:
        if is_offline:
            return True
        assert inspector is not None
        cols = [c['name'] for c in inspector.get_columns(table)]
        return col in cols

    if should_drop_table('clinical_records'):
        if should_drop_col('clinical_records', 'signed_by_doctor_id'):
            op.drop_constraint('fk_clinical_records_signed_doctor', 'clinical_records', type_='foreignkey')
            op.drop_column('clinical_records', 'signed_by_doctor_id')
        if should_drop_col('clinical_records', 'sync_op_id'):
            op.drop_column('clinical_records', 'sync_op_id')
        if should_drop_col('clinical_records', 'signed_at'):
            op.drop_column('clinical_records', 'signed_at')
        if should_drop_col('clinical_records', 'is_finalized'):
            op.drop_column('clinical_records', 'is_finalized')
        if should_drop_col('clinical_records', 'is_draft'):
            op.drop_column('clinical_records', 'is_draft')

    if should_drop_table('patients'):
        if should_drop_col('patients', 'registration_status'):
            op.drop_column('patients', 'registration_status')
        if should_drop_col('patients', 'is_provisional'):
            op.drop_column('patients', 'is_provisional')

    if should_drop_table('nurse_attendance_punches'):
        op.drop_table('nurse_attendance_punches')

    if should_drop_table('sync_attachments'):
        op.drop_table('sync_attachments')

    if should_drop_table('sync_conflicts'):
        op.drop_table('sync_conflicts')

    if should_drop_table('sync_idempotency_log'):
        op.drop_table('sync_idempotency_log')

    if should_drop_table('sync_id_mappings'):
        op.drop_table('sync_id_mappings')

    if should_drop_table('sync_change_log'):
        op.drop_table('sync_change_log')

    if should_drop_table('sync_tenant_sequences'):
        op.drop_table('sync_tenant_sequences')

    if should_drop_table('sync_devices'):
        op.drop_table('sync_devices')

