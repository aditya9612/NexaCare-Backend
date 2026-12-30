import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core.config import create_fresh_settings
from app.core.database import Base
from app.core.database_safety_guard import (
    is_sync_test_environment,
    resolve_alembic_strict_sync_test,
    resolve_isolated_test_database_targets,
    validate_alembic_migration_target,
)

import app.models.user_model  # noqa: F401
import app.models.role_model  # noqa: F401
import app.models.permission_model  # noqa: F401
import app.models.refresh_token_model  # noqa: F401
import app.models.user_security_settings  # noqa: F401
import app.models.patient_model  # noqa: F401
import app.models.referrer_model  # noqa: F401
import app.models.doctor_model  # noqa: F401
import app.models.department_model  # noqa: F401
import app.models.appointment_model  # noqa: F401
import app.models.pharmacy_model  # noqa: F401
import app.models.billing_model  # noqa: F401
import app.models.inventory_model  # noqa: F401
import app.models.lab_model  # noqa: F401
import app.models.nurse_model  # noqa: F401
import app.models.audit_log_model  # noqa: F401
import app.models.bed_allocation_model  # noqa: F401
import app.models.appointment_setting  # noqa: F401
import app.models.hospital_model  # noqa: F401
import app.models.subscription_model  # noqa: F401
import app.models.ai_config_model  # noqa: F401
import app.models.security_model  # noqa: F401
import app.models.staff_model  # noqa: F401
import app.models.icu_telemetry_model  # noqa: F401
import app.models.expense_model  # noqa: F401
import app.models.vendor_model  # noqa: F401
import app.models.transaction_history_model  # noqa: F401
import app.models.chat_model  # noqa: F401
import app.models.voice_model  # noqa: F401
import app.models.whatsapp_model  # noqa: F401
import app.models.analytics_model  # noqa: F401
import app.models.clinical_record_model  # noqa: F401
import app.models.doctor_medical_record_model  # noqa: F401
import app.models.sync_model  # noqa: F401
import app.models  # noqa: F401
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateTable

@compiles(CreateTable, "mysql")
def _compile_create_table(element, compiler, **kw):
    element.element.kwargs["mysql_engine"] = "InnoDB"
    return compiler.visit_create_table(element, **kw)

config = context.config

# Inspect raw alembic.ini / CLI / environment URL sources BEFORE any mutation
x_args = context.get_x_argument(as_dictionary=True)
_raw_ini_url = config.get_main_option("sqlalchemy.url")


def _collect_env_db_urls() -> dict:
    keys = (
        "SYNC_TEST_DATABASE_URL",
        "TEST_DATABASE_URL",
        "ALEMBIC_DATABASE_URL",
        "DATABASE_URL_SYNC",
        "DATABASE_URL",
    )
    return {k: os.environ[k] for k in keys if os.environ.get(k) is not None}


def _extract_target_revisions() -> object:
    rev = getattr(config.cmd_opts, "rev", None) if getattr(config, "cmd_opts", None) else None
    if rev is None and getattr(config, "cmd_opts", None):
        rev = getattr(config.cmd_opts, "revision", None)
    if rev is None:
        try:
            rev = context.get_revision_argument()
        except Exception:
            rev = None
    return rev


def _resolve_and_enforce_alembic_safety() -> str:
    """Fail-closed migration safety gate across CLI, environment, and alembic.ini.

    Enforces strict 'nexacare_offline_sync_test' for Offline Sync Phase 4 ('c4f7a9d2e1b0',
    'd5e8b1c3f2a1', 'e6f9c2d4a3b2', 'head'), test environments, and default invocations.
    NEXACARE_ALLOW_OPERATIONAL_MIGRATION=1 alone cannot weaken Phase 4 sync restrictions;
    legitimate operational deployments must explicitly confirm the exact target database name
    via NEXACARE_CONFIRM_OPERATIONAL_DB=<db_name> outside test mode.
    """
    env_urls = _collect_env_db_urls()
    strict_sync_test = resolve_alembic_strict_sync_test(
        target_revisions=_extract_target_revisions(),
        x_args=x_args,
        env_urls=env_urls,
    )

    # Allow explicit CLI `-x url=...` override during controlled test/offline runs when target is valid
    has_cli_url = any(x_args.get(k) for k in ("url", "db_url", "sqlalchemy.url"))
    cli_effective_url = (
        x_args.get("url") or x_args.get("db_url") or x_args.get("sqlalchemy.url")
    )
    effective = validate_alembic_migration_target(
        x_args=x_args,
        alembic_config_url=_raw_ini_url,
        env_urls=env_urls,
        strict_sync_test=strict_sync_test,
        require_test_env_marker=False,
        allow_cli_override_of_ini=has_cli_url,
    )

    # When explicit sync test mode is active, verify App Settings and Alembic resolve identically
    if strict_sync_test and is_sync_test_environment():
        fresh_settings = create_fresh_settings()
        resolve_isolated_test_database_targets(
            alembic_ini_url=_raw_ini_url if not has_cli_url else None,
            cli_alembic_url=cli_effective_url,
            settings_database_url=fresh_settings.DATABASE_URL,
            settings_database_url_sync=fresh_settings.DATABASE_URL_SYNC,
            require_non_root=True,
            require_credentials=True,
            enforce_app_alembic_match=True,
            require_explicit_sync_test_mode=True,
        )

    return effective


if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

_validated_effective_url = _resolve_and_enforce_alembic_safety()
config.set_main_option("sqlalchemy.url", _validated_effective_url.replace("%", "%%"))


def run_migrations_offline() -> None:
    from sqlalchemy.engine.mock import MockConnection
    from sqlalchemy.inspection import _inspects
    from sqlalchemy.engine import reflection

    class _MockResult:
        def fetchall(self):
            return []
        def fetchone(self):
            return None
        def scalar(self):
            return None

    class _OfflineMockInspector:
        def __init__(self, bind):
            self.bind = bind
        def has_table(self, table_name, **kw):
            return table_name in ('departments', 'staff', 'users')
        def get_table_names(self, **kw):
            return []
        def get_columns(self, table_name, **kw):
            if table_name == 'departments':
                return [{'name': 'id'}, {'name': 'name'}, {'name': 'description'}, {'name': 'is_active'}]
            if table_name == 'staff':
                return [{'name': 'full_name'}, {'name': 'staff_code'}, {'name': 'role_name'}, {'name': 'status'}]
            if table_name == 'users':
                return [{'name': 'branch_id'}]
            return []
        def get_indexes(self, table_name, **kw):
            return []
        def get_foreign_keys(self, table_name, **kw):
            return []
        def get_unique_constraints(self, table_name, **kw):
            return []

    _inspects(MockConnection)(_OfflineMockInspector)
    reflection.Inspector.from_engine = lambda bind: _OfflineMockInspector(bind)

    _orig_execute = MockConnection.execute
    def _patched_execute(self, object_, *multiparams, **params):
        _orig_execute(self, object_, *multiparams, **params)
        return _MockResult()

    MockConnection.execute = _patched_execute

    url = _resolve_and_enforce_alembic_safety()
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    _resolve_and_enforce_alembic_safety()
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
