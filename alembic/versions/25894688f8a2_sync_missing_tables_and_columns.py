"""sync_missing_tables_and_columns

Revision ID: 25894688f8a2
Revises: c7d8e9f0a1b2
Create Date: 2026-11-30 12:17:28.745608

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


revision: str = '25894688f8a2'
down_revision: Union[str, None] = 'c7d8e9f0a1b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    is_offline = context.is_offline_mode()

    if is_offline:
        existing_tables = set()
        existing_columns = {}
    else:
        inspector = sa.inspect(conn)
        existing_tables = set(inspector.get_table_names())
        existing_columns = {
            t: {c['name'] for c in inspector.get_columns(t)}
            for t in ('appointments', 'patients', 'purchases', 'test_orders')
            if t in existing_tables
        }

    # ==========================================
    # 1. CREATE MISSING TABLES
    # ==========================================

    # appointment_settings
    if is_offline or 'appointment_settings' not in existing_tables:
        op.create_table(
            'appointment_settings',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column(
                'operation_mode',
                sa.Enum('fixed_hours', 'twenty_four_seven', 'shift_based', 'custom', name='operationmode'),
                server_default=sa.text("'fixed_hours'"),
                nullable=False,
            ),
            sa.Column('slot_duration_minutes', sa.Integer(), server_default=sa.text('30'), nullable=False),
            sa.Column('working_start_time', sa.Time(), server_default=sa.text("'09:00:00'"), nullable=False),
            sa.Column('working_end_time', sa.Time(), server_default=sa.text("'18:00:00'"), nullable=False),
            sa.Column('lunch_break_enabled', sa.Boolean(), server_default=sa.text('0'), nullable=False),
            sa.Column('lunch_start_time', sa.Time(), nullable=True),
            sa.Column('lunch_end_time', sa.Time(), nullable=True),
            sa.Column('max_advance_booking_days', sa.Integer(), server_default=sa.text('30'), nullable=False),
            sa.Column('allow_overlapping', sa.Boolean(), server_default=sa.text('0'), nullable=False),
            sa.Column('auto_cancel_no_show_minutes', sa.Integer(), server_default=sa.text('30'), nullable=False),
            sa.Column('weekend_booking_enabled', sa.Boolean(), server_default=sa.text('0'), nullable=False),
            sa.Column('buffer_between_slots_minutes', sa.Integer(), server_default=sa.text('0'), nullable=False),
            sa.Column('allow_walk_in', sa.Boolean(), server_default=sa.text('1'), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_appointment_settings_id'), 'appointment_settings', ['id'], unique=False)
        op.create_index(op.f('ix_appointment_settings_hospital_id'), 'appointment_settings', ['hospital_id'], unique=True)
        op.create_index(op.f('ix_appointment_settings_created_at'), 'appointment_settings', ['created_at'], unique=False)

    # billing_settings
    if is_offline or 'billing_settings' not in existing_tables:
        op.create_table(
            'billing_settings',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('currency', sa.String(length=10), server_default=sa.text("'INR'"), nullable=False),
            sa.Column('currency_symbol', sa.String(length=5), server_default=sa.text("'₹'"), nullable=False),
            sa.Column('gst_percentage', sa.Float(), server_default=sa.text('18.0'), nullable=False),
            sa.Column('invoice_prefix', sa.String(length=10), server_default=sa.text("'BIL'"), nullable=False),
            sa.Column('receipt_prefix', sa.String(length=10), server_default=sa.text("'REC'"), nullable=False),
            sa.Column('default_payment_mode', sa.String(length=20), server_default=sa.text("'cash'"), nullable=False),
            sa.Column('round_off_rule', sa.String(length=20), server_default=sa.text("'nearest'"), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_billing_settings_id'), 'billing_settings', ['id'], unique=False)
        op.create_index(op.f('ix_billing_settings_hospital_id'), 'billing_settings', ['hospital_id'], unique=True)
        op.create_index(op.f('ix_billing_settings_created_at'), 'billing_settings', ['created_at'], unique=False)

    # hospital_settings
    if is_offline or 'hospital_settings' not in existing_tables:
        op.create_table(
            'hospital_settings',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('timezone', sa.String(length=50), nullable=False),
            sa.Column('currency', sa.String(length=10), nullable=False),
            sa.Column('gst_number', sa.String(length=50), nullable=True),
            sa.Column('working_hours', sa.String(length=100), nullable=True),
            sa.Column('contact_email', sa.String(length=255), nullable=True),
            sa.Column('contact_phone', sa.String(length=20), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('hospital_id'),
        )
        op.create_index(op.f('ix_hospital_settings_id'), 'hospital_settings', ['id'], unique=False)
        op.create_index(op.f('ix_hospital_settings_created_at'), 'hospital_settings', ['created_at'], unique=False)

    # knowledge_embeddings
    if is_offline or 'knowledge_embeddings' not in existing_tables:
        op.create_table(
            'knowledge_embeddings',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('source_type', sa.String(length=20), nullable=False),
            sa.Column('source_id', sa.Integer(), nullable=False),
            sa.Column('language', sa.String(length=10), nullable=False),
            sa.Column('content_hash', sa.String(length=64), nullable=False),
            sa.Column('embedding_model', sa.String(length=100), nullable=False),
            sa.Column('embedding', sa.Text(), nullable=False),
            sa.Column('is_active', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id']),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('source_type', 'source_id', name='uq_knowledge_embeddings_source'),
        )
        op.create_index(op.f('ix_knowledge_embeddings_id'), 'knowledge_embeddings', ['id'], unique=False)
        op.create_index(op.f('ix_knowledge_embeddings_hospital_id'), 'knowledge_embeddings', ['hospital_id'], unique=False)
        op.create_index(op.f('ix_knowledge_embeddings_source_type'), 'knowledge_embeddings', ['source_type'], unique=False)
        op.create_index(op.f('ix_knowledge_embeddings_source_id'), 'knowledge_embeddings', ['source_id'], unique=False)
        op.create_index(op.f('ix_knowledge_embeddings_language'), 'knowledge_embeddings', ['language'], unique=False)
        op.create_index(op.f('ix_knowledge_embeddings_content_hash'), 'knowledge_embeddings', ['content_hash'], unique=False)
        op.create_index(op.f('ix_knowledge_embeddings_is_active'), 'knowledge_embeddings', ['is_active'], unique=False)
        op.create_index(op.f('ix_knowledge_embeddings_created_at'), 'knowledge_embeddings', ['created_at'], unique=False)

    # notification_settings
    if is_offline or 'notification_settings' not in existing_tables:
        op.create_table(
            'notification_settings',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('hospital_id', sa.Integer(), nullable=False),
            sa.Column('sms_on_appointment', sa.Boolean(), nullable=False),
            sa.Column('email_on_appointment', sa.Boolean(), nullable=False),
            sa.Column('sms_on_billing', sa.Boolean(), nullable=False),
            sa.Column('email_on_billing', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['hospital_id'], ['hospitals.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('hospital_id'),
        )
        op.create_index(op.f('ix_notification_settings_id'), 'notification_settings', ['id'], unique=False)
        op.create_index(op.f('ix_notification_settings_created_at'), 'notification_settings', ['created_at'], unique=False)

    # push_subscriptions
    if is_offline or 'push_subscriptions' not in existing_tables:
        op.create_table(
            'push_subscriptions',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('user_id', sa.Integer(), nullable=False),
            sa.Column('endpoint', sa.String(length=500), nullable=False),
            sa.Column('p256dh', sa.String(length=255), nullable=False),
            sa.Column('auth', sa.String(length=255), nullable=False),
            sa.Column('is_active', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['user_id'], ['users.id']),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('user_id', 'endpoint', name='uix_push_sub_user_endpoint'),
        )
        op.create_index(op.f('ix_push_subscriptions_id'), 'push_subscriptions', ['id'], unique=False)
        op.create_index(op.f('ix_push_subscriptions_user_id'), 'push_subscriptions', ['user_id'], unique=False)
        op.create_index(op.f('ix_push_subscriptions_is_active'), 'push_subscriptions', ['is_active'], unique=False)
        op.create_index(op.f('ix_push_subscriptions_created_at'), 'push_subscriptions', ['created_at'], unique=False)

    # user_preferences
    if is_offline or 'user_preferences' not in existing_tables:
        op.create_table(
            'user_preferences',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('user_id', sa.Integer(), nullable=False),
            sa.Column('theme', sa.String(length=20), nullable=False),
            sa.Column('language', sa.String(length=10), nullable=False),
            sa.Column('email_notifications', sa.Boolean(), nullable=False),
            sa.Column('sms_notifications', sa.Boolean(), nullable=False),
            sa.Column('compact_mode', sa.Boolean(), nullable=False),
            sa.Column('push_notifications', sa.Boolean(), nullable=False),
            sa.Column('critical_emergency_alerts', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('user_id'),
        )
        op.create_index(op.f('ix_user_preferences_id'), 'user_preferences', ['id'], unique=False)
        op.create_index(op.f('ix_user_preferences_created_at'), 'user_preferences', ['created_at'], unique=False)

    # user_security_settings
    if is_offline or 'user_security_settings' not in existing_tables:
        op.create_table(
            'user_security_settings',
            sa.Column('user_id', sa.Integer(), nullable=False),
            sa.Column('is_2fa_enabled', sa.Boolean(), server_default=sa.text('0'), nullable=False),
            sa.Column('totp_secret_encrypted', sa.String(length=500), nullable=True),
            sa.Column('recovery_codes_hashed', sa.JSON(), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('user_id'),
        )

    # patient_updates
    if is_offline or 'patient_updates' not in existing_tables:
        op.create_table(
            'patient_updates',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('patient_id', sa.Integer(), nullable=False),
            sa.Column('nurse_id', sa.Integer(), nullable=False),
            sa.Column('update_type', sa.String(length=100), nullable=False),
            sa.Column('message', sa.Text(), nullable=False),
            sa.Column('severity', sa.String(length=50), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['nurse_id'], ['nurses.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['patient_id'], ['patients.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_patient_updates_id'), 'patient_updates', ['id'], unique=False)
        op.create_index(op.f('ix_patient_updates_patient_id'), 'patient_updates', ['patient_id'], unique=False)
        op.create_index(op.f('ix_patient_updates_nurse_id'), 'patient_updates', ['nurse_id'], unique=False)
        op.create_index(op.f('ix_patient_updates_update_type'), 'patient_updates', ['update_type'], unique=False)
        op.create_index(op.f('ix_patient_updates_severity'), 'patient_updates', ['severity'], unique=False)
        op.create_index(op.f('ix_patient_updates_created_at'), 'patient_updates', ['created_at'], unique=False)

    # lab_ocr_extractions
    if is_offline or 'lab_ocr_extractions' not in existing_tables:
        op.create_table(
            'lab_ocr_extractions',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('test_order_id', sa.Integer(), nullable=False),
            sa.Column('patient_id', sa.Integer(), nullable=True),
            sa.Column('report_id', sa.Integer(), nullable=True),
            sa.Column('extracted_patient_code', sa.String(length=50), nullable=True),
            sa.Column('extracted_first_name', sa.String(length=100), nullable=True),
            sa.Column('extracted_last_name', sa.String(length=100), nullable=True),
            sa.Column('file_path', sa.String(length=500), nullable=False),
            sa.Column('status', sa.String(length=50), nullable=False),
            sa.Column('model_used', sa.String(length=100), nullable=True),
            sa.Column('extracted_by', sa.Integer(), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['extracted_by'], ['users.id'], ondelete='SET NULL'),
            sa.ForeignKeyConstraint(['patient_id'], ['patients.id'], ondelete='SET NULL'),
            sa.ForeignKeyConstraint(['report_id'], ['lab_reports.id'], ondelete='SET NULL'),
            sa.ForeignKeyConstraint(['test_order_id'], ['test_orders.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_lab_ocr_extractions_id'), 'lab_ocr_extractions', ['id'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extractions_test_order_id'), 'lab_ocr_extractions', ['test_order_id'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extractions_patient_id'), 'lab_ocr_extractions', ['patient_id'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extractions_report_id'), 'lab_ocr_extractions', ['report_id'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extractions_extracted_patient_code'), 'lab_ocr_extractions', ['extracted_patient_code'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extractions_status'), 'lab_ocr_extractions', ['status'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extractions_created_at'), 'lab_ocr_extractions', ['created_at'], unique=False)

    # lab_ocr_extraction_items
    if is_offline or 'lab_ocr_extraction_items' not in existing_tables:
        op.create_table(
            'lab_ocr_extraction_items',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('ocr_extraction_id', sa.Integer(), nullable=False),
            sa.Column('parameter_name', sa.String(length=255), nullable=False),
            sa.Column('result_value', sa.String(length=255), nullable=True),
            sa.Column('normal_range', sa.String(length=255), nullable=True),
            sa.Column('unit', sa.String(length=50), nullable=True),
            sa.Column('remarks', sa.String(length=500), nullable=True),
            sa.Column('is_matched_catalog', sa.Boolean(), nullable=False),
            sa.Column('status', sa.String(length=50), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['ocr_extraction_id'], ['lab_ocr_extractions.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_lab_ocr_extraction_items_id'), 'lab_ocr_extraction_items', ['id'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extraction_items_ocr_extraction_id'), 'lab_ocr_extraction_items', ['ocr_extraction_id'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extraction_items_parameter_name'), 'lab_ocr_extraction_items', ['parameter_name'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extraction_items_status'), 'lab_ocr_extraction_items', ['status'], unique=False)
        op.create_index(op.f('ix_lab_ocr_extraction_items_created_at'), 'lab_ocr_extraction_items', ['created_at'], unique=False)

    # ==========================================
    # 2. ADD MISSING COLUMNS TO EXISTING TABLES
    # ==========================================

    # appointments
    apt_cols = existing_columns.get('appointments', set())
    if is_offline or 'check_in_time' not in apt_cols:
        op.add_column('appointments', sa.Column('check_in_time', sa.DateTime(), nullable=True))
    if is_offline or 'check_out_time' not in apt_cols:
        op.add_column('appointments', sa.Column('check_out_time', sa.DateTime(), nullable=True))
    if is_offline or 'queue_token' not in apt_cols:
        op.add_column('appointments', sa.Column('queue_token', sa.String(length=50), nullable=True))
        op.create_index(op.f('ix_appointments_queue_token'), 'appointments', ['queue_token'], unique=False)
    if is_offline or 'queue_status' not in apt_cols:
        op.add_column('appointments', sa.Column('queue_status', sa.String(length=50), nullable=True))
        op.create_index(op.f('ix_appointments_queue_status'), 'appointments', ['queue_status'], unique=False)

    # patients
    patient_cols = existing_columns.get('patients', set())
    if is_offline or 'diagnosis' not in patient_cols:
        # Add nullable first, populate existing rows with empty string, then make NOT NULL
        op.add_column('patients', sa.Column('diagnosis', sa.Text(), nullable=True))
        op.execute(sa.text("UPDATE patients SET diagnosis = '' WHERE diagnosis IS NULL"))
        op.alter_column('patients', 'diagnosis', existing_type=sa.Text(), nullable=False)

    if is_offline or 'guardian_patient_id' not in patient_cols:
        op.add_column('patients', sa.Column('guardian_patient_id', sa.Integer(), nullable=True))
        op.create_index(op.f('ix_patients_guardian_patient_id'), 'patients', ['guardian_patient_id'], unique=False)
        op.create_foreign_key(
            'fk_patients_guardian_patient_id_patients',
            'patients',
            'patients',
            ['guardian_patient_id'],
            ['id'],
            ondelete='SET NULL',
        )

    if is_offline or 'relationship_to_guardian' not in patient_cols:
        op.add_column('patients', sa.Column('relationship_to_guardian', sa.String(length=50), nullable=True))

    # purchases
    purchases_cols = existing_columns.get('purchases', set())
    if is_offline or 'received_by' not in purchases_cols:
        op.add_column('purchases', sa.Column('received_by', sa.Integer(), nullable=True))
        op.create_foreign_key('fk_purchases_received_by_users', 'purchases', 'users', ['received_by'], ['id'])

    if is_offline or 'is_deleted' not in purchases_cols:
        op.add_column('purchases', sa.Column('is_deleted', sa.Boolean(), nullable=False, server_default=sa.text('0')))
        op.create_index(op.f('ix_purchases_is_deleted'), 'purchases', ['is_deleted'], unique=False)

    if is_offline or 'deleted_at' not in purchases_cols:
        op.add_column('purchases', sa.Column('deleted_at', sa.DateTime(), nullable=True))

    # test_orders
    test_orders_cols = existing_columns.get('test_orders', set())
    if is_offline or 'created_by' not in test_orders_cols:
        op.add_column('test_orders', sa.Column('created_by', sa.Integer(), nullable=True))
        op.create_foreign_key(
            'fk_test_orders_created_by_users',
            'test_orders',
            'users',
            ['created_by'],
            ['id'],
            ondelete='SET NULL',
        )


def downgrade() -> None:
    conn = op.get_bind()
    is_offline = context.is_offline_mode()

    if is_offline:
        existing_tables = set()
        existing_columns = {}
    else:
        inspector = sa.inspect(conn)
        existing_tables = set(inspector.get_table_names())
        existing_columns = {
            t: {c['name'] for c in inspector.get_columns(t)}
            for t in ('appointments', 'patients', 'purchases', 'test_orders')
            if t in existing_tables
        }

    # Revert test_orders.created_by
    if is_offline or 'test_orders' in existing_tables:
        test_orders_cols = existing_columns.get('test_orders', set())
        if is_offline or 'created_by' in test_orders_cols:
            op.drop_constraint('fk_test_orders_created_by_users', 'test_orders', type_='foreignkey')
            op.drop_column('test_orders', 'created_by')

    # Revert purchases columns
    if is_offline or 'purchases' in existing_tables:
        purchases_cols = existing_columns.get('purchases', set())
        if is_offline or 'received_by' in purchases_cols:
            op.drop_constraint('fk_purchases_received_by_users', 'purchases', type_='foreignkey')
            op.drop_column('purchases', 'received_by')
        if is_offline or 'deleted_at' in purchases_cols:
            op.drop_column('purchases', 'deleted_at')
        if is_offline or 'is_deleted' in purchases_cols:
            op.drop_index(op.f('ix_purchases_is_deleted'), table_name='purchases')
            op.drop_column('purchases', 'is_deleted')

    # Revert patients columns
    if is_offline or 'patients' in existing_tables:
        patient_cols = existing_columns.get('patients', set())
        if is_offline or 'relationship_to_guardian' in patient_cols:
            op.drop_column('patients', 'relationship_to_guardian')
        if is_offline or 'guardian_patient_id' in patient_cols:
            op.drop_constraint('fk_patients_guardian_patient_id_patients', 'patients', type_='foreignkey')
            op.drop_index(op.f('ix_patients_guardian_patient_id'), table_name='patients')
            op.drop_column('patients', 'guardian_patient_id')
        if is_offline or 'diagnosis' in patient_cols:
            op.drop_column('patients', 'diagnosis')

    # Revert appointments columns
    if is_offline or 'appointments' in existing_tables:
        apt_cols = existing_columns.get('appointments', set())
        if is_offline or 'queue_status' in apt_cols:
            op.drop_index(op.f('ix_appointments_queue_status'), table_name='appointments')
            op.drop_column('appointments', 'queue_status')
        if is_offline or 'queue_token' in apt_cols:
            op.drop_index(op.f('ix_appointments_queue_token'), table_name='appointments')
            op.drop_column('appointments', 'queue_token')
        if is_offline or 'check_out_time' in apt_cols:
            op.drop_column('appointments', 'check_out_time')
        if is_offline or 'check_in_time' in apt_cols:
            op.drop_column('appointments', 'check_in_time')

    # Drop missing tables in reverse order of creation
    if is_offline or 'lab_ocr_extraction_items' in existing_tables:
        op.drop_table('lab_ocr_extraction_items')
    if is_offline or 'lab_ocr_extractions' in existing_tables:
        op.drop_table('lab_ocr_extractions')
    if is_offline or 'patient_updates' in existing_tables:
        op.drop_table('patient_updates')
    if is_offline or 'user_security_settings' in existing_tables:
        op.drop_table('user_security_settings')
    if is_offline or 'user_preferences' in existing_tables:
        op.drop_table('user_preferences')
    if is_offline or 'push_subscriptions' in existing_tables:
        op.drop_table('push_subscriptions')
    if is_offline or 'notification_settings' in existing_tables:
        op.drop_table('notification_settings')
    if is_offline or 'knowledge_embeddings' in existing_tables:
        op.drop_table('knowledge_embeddings')
    if is_offline or 'hospital_settings' in existing_tables:
        op.drop_table('hospital_settings')
    if is_offline or 'billing_settings' in existing_tables:
        op.drop_table('billing_settings')
    if is_offline or 'appointment_settings' in existing_tables:
        op.drop_table('appointment_settings')
