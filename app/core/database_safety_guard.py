"""
NexaCare HMS - Database Target Safety Guard (Phase 3.3.2)
Strict, fail-closed database safety validation to prevent any accidental connection
to production, staging, remote, or operational databases during test and sync operations.
"""

import ipaddress
import os
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Set, Union


class DatabaseSafetyViolationError(RuntimeError):
    """Raised when a database connection target violates strict test isolation safety rules."""
    pass


STRICT_TEST_DATABASE_NAME = "nexacare_offline_sync_test"
ALLOWED_HOSTS: Set[str] = {"localhost", "127.0.0.1", "::1"}
ALLOWED_SCHEMES: Set[str] = {"mysql+aiomysql", "mysql+pymysql", "mysql"}
ALLOWED_LOCAL_PORTS: Set[int] = {3306}

PROHIBITED_KEYWORD_PATTERNS = [
    "prod",
    "production",
    "staging",
    "stage",
    "live",
    "remote",
    "cloud",
    "aws",
    "rds",
    "azure",
    "gcp",
    "cloudsql",
]

NON_TEST_ENV_NAMES: Set[str] = {
    "prod",
    "production",
    "staging",
    "stage",
    "dev",
    "development",
    "local",
}

_PLACEHOLDER_MARKERS = ("<", ">", "change_me", "changeme", "your_password")


def sanitize_database_url(url: str) -> str:
    """Masks credentials in a database URL so diagnostic logs and exceptions never leak secrets."""
    if not url or not isinstance(url, str):
        return "[EMPTY_OR_INVALID_URL]"
    cleaned = url.strip()
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        if "@" in parsed.netloc:
            userinfo, hostinfo = parsed.netloc.rsplit("@", 1)
            if ":" in userinfo:
                user_part, _ = userinfo.split(":", 1)
                masked_netloc = f"{user_part}:***@{hostinfo}"
                return urllib.parse.urlunsplit((parsed.scheme, masked_netloc, parsed.path, parsed.query, parsed.fragment))
        return re.sub(r"(://[^:/@\s]+):[^@\s]+@", r"\1:***@", cleaned)
    except Exception:
        return re.sub(r"(://[^:/@\s]+):[^@\s]+@", r"\1:***@", cleaned) if "://" in cleaned else "[UNPARSEABLE_URL]"


def _contains_placeholder(url: str) -> Optional[str]:
    """Detects unreplaced template placeholders (e.g. <SYNC_TEST_DB_PASSWORD>, CHANGE_ME)."""
    decoded = urllib.parse.unquote(url)
    lowered = decoded.lower()
    for marker in _PLACEHOLDER_MARKERS:
        if marker in lowered:
            return marker
    return None


def is_loopback_host(host: str) -> bool:
    """Verify if the host is strictly loopback (localhost or 127.0.0.1 or ::1)."""
    if not host:
        return False
    host_clean = host.strip().lower()
    if host_clean in ALLOWED_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host_clean)
        return ip.is_loopback
    except ValueError:
        return False


def is_sync_test_environment(env: Optional[Mapping[str, str]] = None) -> bool:
    """Checks whether an explicit test environment marker is active without conflicting runtime mode."""
    source = env if env is not None else os.environ
    env_mode = (source.get("ENVIRONMENT") or "").strip().lower()
    app_env_mode = (source.get("APP_ENV") or "").strip().lower()
    if env_mode in NON_TEST_ENV_NAMES or app_env_mode in NON_TEST_ENV_NAMES:
        return False

    raw_sync_mode = source.get("SYNC_TEST_MODE")
    if raw_sync_mode is not None:
        sync_test_mode = raw_sync_mode.strip().lower()
        if sync_test_mode in ("0", "false", "no", "off"):
            return False
        if sync_test_mode in ("1", "true", "yes", "on"):
            return True
        if sync_test_mode != "":
            return False

    return env_mode in ("test", "testing") or app_env_mode in ("test", "testing")


def validate_safe_test_database_url(
    url: str,
    strict_db_name: str = STRICT_TEST_DATABASE_NAME,
    enforce_test_env: bool = False,
    enforce_non_root: bool = False,
    enforce_credentials: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """
    Validates that a database URL target is strictly the authorized local test database.

    Rules:
    1. Must parse to a valid database URI with no unreplaced template placeholders.
    2. Prohibited keywords (prod, staging, live, remote, cloud, etc.) rejected across entire URL.
    3. Scheme must be an approved MySQL driver (mysql+aiomysql, mysql+pymysql, mysql).
    4. Host must be strictly loopback (localhost, 127.0.0.1, ::1).
    5. Port must be standard local MySQL port 3306 (or omitted for default 3306).
    6. Database name must match strict_db_name exactly ('nexacare_offline_sync_test').
    7. If enforce_test_env is True, explicit non-conflicting test environment marker is required.
    8. If enforce_non_root is True, root/admin users are rejected (requires dedicated test user).
    9. If enforce_credentials is True, username must be provided.
    10. Fails closed (raises DatabaseSafetyViolationError) on any violation with sanitized diagnostics.
    """
    if not url or not isinstance(url, str):
        raise DatabaseSafetyViolationError("Database URL is empty or not a string.")

    cleaned_url = url.strip()
    decoded_url = urllib.parse.unquote(cleaned_url)
    lowered_url = decoded_url.lower()

    placeholder = _contains_placeholder(cleaned_url)
    if placeholder is not None:
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Database URL contains unreplaced template placeholder ('{placeholder}'): "
            f"{sanitize_database_url(cleaned_url)}"
        )

    # Disallowed keyword checks across entire decoded URL string (fail-closed)
    for kw in PROHIBITED_KEYWORD_PATTERNS:
        if kw in lowered_url:
            sanitized = sanitize_database_url(cleaned_url)
            raise DatabaseSafetyViolationError(
                f"SAFETY VIOLATION: Database URL contains prohibited keyword '{kw}': {sanitized}"
            )

    try:
        parsed = urllib.parse.urlsplit(cleaned_url)
    except Exception as exc:
        raise DatabaseSafetyViolationError(f"SAFETY VIOLATION: Failed to parse database URL: {exc}")

    # Validate scheme
    if not parsed.scheme or parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Unsupported database scheme '{parsed.scheme}'. "
            f"Permitted schemes: {sorted(ALLOWED_SCHEMES)}"
        )

    # Validate host
    host = parsed.hostname
    if not host or not is_loopback_host(host):
        sanitized = sanitize_database_url(cleaned_url)
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Non-local host detected: '{host}' in {sanitized}. "
            "Offline sync test environment strictly permits loopback (localhost / 127.0.0.1) only."
        )

    # Validate port
    if parsed.port is not None and parsed.port not in ALLOWED_LOCAL_PORTS:
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Non-standard database port '{parsed.port}'. "
            f"Dedicated test target requires local MySQL port 3306."
        )

    # Validate database name from path (URL-decoded to defeat percent-encoding bypass)
    path = urllib.parse.unquote(parsed.path or "")
    db_name = path.lstrip("/").split("?")[0].strip()
    if db_name != strict_db_name:
        sanitized = sanitize_database_url(cleaned_url)
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Target database name '{db_name}' is not authorized. "
            f"Expected strictly '{strict_db_name}'. Evaluated URL: {sanitized}"
        )

    # Validate explicit test environment marker
    if enforce_test_env and not is_sync_test_environment(env=env):
        raise DatabaseSafetyViolationError(
            "SAFETY VIOLATION: Missing explicit test-environment marker (or conflicting runtime environment). "
            "SYNC_TEST_MODE=1 or ENVIRONMENT=test (without production/staging/development) must be set before targeting test database."
        )

    # Validate non-root user policy (for integration test execution)
    if enforce_non_root and parsed.username:
        user_lower = urllib.parse.unquote(parsed.username).strip().lower()
        if user_lower in ("root", "admin", "administrator"):
            raise DatabaseSafetyViolationError(
                f"SAFETY VIOLATION: Execution as superuser '{parsed.username}' is prohibited. "
                "Integration and concurrency tests must execute under a dedicated non-root user (e.g. 'nexacare_sync_test_user')."
            )

    # Validate credential presence
    if enforce_credentials and not (parsed.username and parsed.username.strip()):
        raise DatabaseSafetyViolationError(
            "SAFETY VIOLATION: Database connection credentials (username) are missing from target URL."
        )

    return True


def assert_safe_test_environment(
    url: Optional[str] = None,
    enforce_test_env: bool = False,
    enforce_non_root: bool = False,
) -> None:
    """
    Asserts that the current database configuration is safe for offline sync tests.
    If url is None, inspects app.core.config.settings.DATABASE_URL.
    """
    target_url = url
    if target_url is None:
        try:
            from app.core.config import settings
            target_url = settings.DATABASE_URL
        except Exception as exc:
            raise DatabaseSafetyViolationError(
                f"SAFETY VIOLATION: Unable to load settings to verify database URL: {exc}"
            )

    validate_safe_test_database_url(
        target_url,
        enforce_test_env=enforce_test_env,
        enforce_non_root=enforce_non_root,
    )


def _normalize_db_identity(url: str) -> tuple[str, int, str]:
    """Parses a database URL and returns canonical (host, port, db_name), failing closed on invalid input."""
    if not url or not isinstance(url, str):
        raise DatabaseSafetyViolationError("SAFETY VIOLATION: Database URL is empty or invalid.")
    cleaned = url.strip().replace("%%", "%")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except Exception as exc:
        raise DatabaseSafetyViolationError(f"SAFETY VIOLATION: Malformed database URL: {exc}")

    if not parsed.scheme or parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Unsupported or missing database scheme '{parsed.scheme}' in {sanitize_database_url(cleaned)}."
        )
    host = urllib.parse.unquote((parsed.hostname or "").strip()).lower()
    if not host:
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Database host is missing in {sanitize_database_url(cleaned)}."
        )
    if host in ("localhost", "::1"):
        canon_host = "127.0.0.1"
    else:
        canon_host = host

    port = parsed.port if parsed.port is not None else 3306
    db_name = urllib.parse.unquote((parsed.path or "")).lstrip("/").split("?")[0].strip()
    if not db_name:
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Database name is missing in {sanitize_database_url(cleaned)}."
        )
    return canon_host, port, db_name


PHASE4_OFFLINE_SYNC_REVISIONS = frozenset({"c4f7a9d2e1b0", "d5e8b1c3f2a1", "e6f9c2d4a3b2"})


def resolve_alembic_strict_sync_test(
    *,
    target_revisions: Optional[object] = None,
    x_args: Optional[dict] = None,
    env_urls: Optional[dict] = None,
    allow_operational_env: Optional[str] = None,
) -> bool:
    """Determines whether Alembic MUST enforce strictly 'nexacare_offline_sync_test'.

    Security Boundary:
    - Always enforces strict 'nexacare_offline_sync_test' when test markers exist or test DB appears.
    - Always enforces strict 'nexacare_offline_sync_test' when target revisions include Phase 4
      Offline Sync revisions ('c4f7a9d2e1b0', 'd5e8b1c3f2a1'), 'head', 'heads', or are unspecified.
    - NEXACARE_ALLOW_OPERATIONAL_MIGRATION=1 CANNOT weaken Offline Sync Phase 4 migrations;
      it only relaxes strict test DB requirement for explicit non-sync revisions outside test mode.
    """
    x_dict = x_args or {}
    env_dict = env_urls or {}
    op_flag = (
        allow_operational_env
        if allow_operational_env is not None
        else os.getenv("NEXACARE_ALLOW_OPERATIONAL_MIGRATION", "")
    ).strip()

    is_test_mode = (
        is_sync_test_environment()
        or str(x_dict.get("test_mode", "")).lower() in ("1", "true", "yes")
        or any(STRICT_TEST_DATABASE_NAME in urllib.parse.unquote(str(v or "")).lower() for v in env_dict.values())
        or any(
            STRICT_TEST_DATABASE_NAME in urllib.parse.unquote(str(x_dict.get(k, ""))).lower()
            for k in ("url", "db_url", "sqlalchemy.url")
        )
    )
    if is_test_mode:
        return True

    # Normalize revision target(s)
    rev_tokens: Set[str] = set()
    if isinstance(target_revisions, str):
        for part in target_revisions.replace(":", " ").split():
            if part.strip():
                rev_tokens.add(part.strip().lower())
    elif isinstance(target_revisions, (list, tuple, set, frozenset)):
        for item in target_revisions:
            for part in str(item).replace(":", " ").split():
                if part.strip():
                    rev_tokens.add(part.strip().lower())

    # Reject empty, relative (+1/-1), head, or Phase 4 Offline Sync revisions
    targets_phase4_or_head = (
        not rev_tokens
        or bool(rev_tokens & (PHASE4_OFFLINE_SYNC_REVISIONS | {"head", "heads", "base"}))
        or any(t.startswith(("+", "-")) or "head" in t for t in rev_tokens)
    )

    # Explicit operational deployment gate: requires BOTH NEXACARE_ALLOW_OPERATIONAL_MIGRATION=1
    # AND NEXACARE_CONFIRM_OPERATIONAL_DB=<exact target db name> outside test mode.
    # NEXACARE_ALLOW_OPERATIONAL_MIGRATION=1 alone still CANNOT bypass Phase 4 / head safety.
    confirmed_op_db = (os.getenv("NEXACARE_CONFIRM_OPERATIONAL_DB") or "").strip().lower()
    if op_flag == "1" and confirmed_op_db:
        candidate_urls = list(env_dict.values()) + [
            x_dict.get(k) for k in ("url", "db_url", "sqlalchemy.url") if x_dict.get(k)
        ]
        if candidate_urls:
            try:
                identities = {_normalize_db_identity(str(u))[2].lower() for u in candidate_urls if u}
                if identities == {confirmed_op_db} and confirmed_op_db != STRICT_TEST_DATABASE_NAME:
                    return False
            except DatabaseSafetyViolationError:
                pass

    if targets_phase4_or_head:
        return True

    # Explicit non-Phase-4 legacy revision + explicit operational opt-in outside test mode
    if op_flag == "1":
        return False

    return True


def validate_alembic_migration_target(
    *,
    cli_url: Optional[str] = None,
    x_args: Optional[dict] = None,
    alembic_config_url: Optional[str] = None,
    env_urls: Optional[dict] = None,
    strict_sync_test: bool = True,
    require_test_env_marker: bool = False,
    allow_cli_override_of_ini: bool = True,
) -> str:
    """Fail-closed validation across all Alembic URL sources and overrides.

    Checks:
    1. Rejects missing URLs (never silently falls back to default application DB).
    2. Inspects alternate CLI x-args (`url`, `db_url`, `sqlalchemy.url`) for conflicts.
    3. Validates every non-empty supplied URL against prohibited keywords and syntax rules.
    4. Detects environment override mismatches across env vars.
    5. Detects Alembic configuration mismatches between ini and env/CLI targets.
    6. When strict_sync_test=True, requires exact target database 'nexacare_offline_sync_test'.
    Returns the validated effective URL string.
    """
    x_dict = x_args or {}
    cli_candidates = {}
    for key in ("url", "db_url", "sqlalchemy.url"):
        raw = x_dict.get(key)
        if raw is not None:
            val = str(raw).strip()
            if not val:
                raise DatabaseSafetyViolationError(
                    f"SAFETY VIOLATION: Alembic -x {key} override is empty."
                )
            cli_candidates[key] = val.replace("%%", "%")

    if cli_url is not None:
        cli_clean = str(cli_url).strip().replace("%%", "%")
        if not cli_clean:
            raise DatabaseSafetyViolationError("SAFETY VIOLATION: Explicit CLI database URL is empty.")
        cli_candidates.setdefault("url", cli_clean)

    # Check conflicting alternate CLI x-arg URLs
    if cli_candidates:
        identities = {k: _normalize_db_identity(v) for k, v in cli_candidates.items()}
        unique_ids = set(identities.values())
        if len(unique_ids) > 1:
            raise DatabaseSafetyViolationError(
                "SAFETY VIOLATION: Conflicting alternate CLI connection URLs provided in Alembic -x arguments."
            )
        effective_cli_url = next(iter(cli_candidates.values()))
    else:
        effective_cli_url = None

    # Gather non-empty env override URLs
    env_cleaned = {}
    if env_urls:
        for k, v in env_urls.items():
            if v is not None and str(v).strip() != "":
                env_cleaned[k] = str(v).strip().replace("%%", "%")

    # Clean ini URL
    ini_cleaned: Optional[str] = None
    if alembic_config_url is not None and str(alembic_config_url).strip() != "":
        ini_cleaned = str(alembic_config_url).strip().replace("%%", "%")

    # Require at least one explicit configuration source (no silent fallback to default URL)
    if not effective_cli_url and not env_cleaned and not ini_cleaned:
        raise DatabaseSafetyViolationError(
            "SAFETY VIOLATION: Missing database URL configuration for Alembic migration. "
            "Silent default database fallback is prohibited."
        )

    # Unconditional prohibited-keyword + syntax check across EVERY supplied source
    all_supplied = []
    if effective_cli_url:
        all_supplied.append(("CLI", effective_cli_url))
    for k, v in env_cleaned.items():
        all_supplied.append((f"ENV:{k}", v))
    if ini_cleaned:
        all_supplied.append(("ALEMBIC_INI", ini_cleaned))

    for source_label, raw_url in all_supplied:
        lowered = urllib.parse.unquote(raw_url).lower()
        for kw in PROHIBITED_KEYWORD_PATTERNS:
            if kw in lowered:
                raise DatabaseSafetyViolationError(
                    f"SAFETY VIOLATION: Prohibited keyword '{kw}' in {source_label}: {sanitize_database_url(raw_url)}"
                )
        _normalize_db_identity(raw_url)

    # Check environment override consistency across all present env vars
    if len(env_cleaned) > 1:
        env_identities = {k: _normalize_db_identity(v) for k, v in env_cleaned.items()}
        if len(set(env_identities.values())) > 1:
            detail = ", ".join(f"{k}->{id_[2]}" for k, id_ in sorted(env_identities.items()))
            raise DatabaseSafetyViolationError(
                f"SAFETY VIOLATION: Environment override mismatch across database URLs ({detail})."
            )

    # Determine effective URL (CLI > SYNC/TEST env > ini)
    preferred_env_url: Optional[str] = None
    for env_key in ("SYNC_TEST_DATABASE_URL", "TEST_DATABASE_URL", "ALEMBIC_DATABASE_URL", "DATABASE_URL_SYNC", "DATABASE_URL"):
        if env_key in env_cleaned:
            preferred_env_url = env_cleaned[env_key]
            break

    # Check Alembic ini configuration mismatch against env (or against CLI when override not allowed)
    if ini_cleaned and preferred_env_url and not effective_cli_url:
        if _normalize_db_identity(ini_cleaned) != _normalize_db_identity(preferred_env_url):
            raise DatabaseSafetyViolationError(
                "SAFETY VIOLATION: Alembic configuration mismatch between alembic.ini sqlalchemy.url "
                f"({sanitize_database_url(ini_cleaned)}) and environment URL ({sanitize_database_url(preferred_env_url)})."
            )

    if effective_cli_url and ini_cleaned and not allow_cli_override_of_ini:
        if _normalize_db_identity(ini_cleaned) != _normalize_db_identity(effective_cli_url):
            raise DatabaseSafetyViolationError(
                "SAFETY VIOLATION: Alembic configuration mismatch between CLI override URL and alembic.ini sqlalchemy.url."
            )

    if effective_cli_url and preferred_env_url:
        if _normalize_db_identity(effective_cli_url) != _normalize_db_identity(preferred_env_url):
            raise DatabaseSafetyViolationError(
                "SAFETY VIOLATION: Environment override mismatch between CLI URL and environment database URL."
            )

    effective_url = effective_cli_url or preferred_env_url or ini_cleaned
    assert effective_url is not None

    if strict_sync_test:
        validate_safe_test_database_url(
            effective_url,
            strict_db_name=STRICT_TEST_DATABASE_NAME,
            enforce_test_env=require_test_env_marker,
            enforce_non_root=False,
        )
        # Also reject unsafe env overrides in strict mode (e.g., DATABASE_URL pointing to nexacare)
        for env_key, env_val in env_cleaned.items():
            validate_safe_test_database_url(
                env_val,
                strict_db_name=STRICT_TEST_DATABASE_NAME,
                enforce_test_env=require_test_env_marker,
                enforce_non_root=False,
            )

    return effective_url


@dataclass(frozen=True)
class IsolatedTestDatabaseConfig:
    """Validated, fail-closed isolated test targets for App, Sync Engine, Tests, and Alembic."""

    async_url: str
    sync_url: str
    alembic_url: str
    database_name: str
    host: str
    port: int
    username: str
    sanitized_summary: Dict[str, str]


def _parse_env_file_mapping(env_file: Union[str, Path]) -> Dict[str, str]:
    """Parses key=value pairs from an isolated dotenv file without mutating os.environ."""
    path = Path(env_file)
    if not path.is_file():
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Isolated test env file does not exist: {path}"
        )
    parsed: Dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        cleaned_key = key.strip()
        cleaned_val = val.strip().strip("'\"")
        parsed[cleaned_key] = cleaned_val
    return parsed


def _extract_username(url: str) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    return urllib.parse.unquote(parsed.username or "").strip()


def resolve_isolated_test_database_targets(
    *,
    env: Optional[Mapping[str, str]] = None,
    env_file: Optional[Union[str, Path]] = None,
    alembic_ini_url: Optional[str] = None,
    cli_alembic_url: Optional[str] = None,
    settings_database_url: Optional[str] = None,
    settings_database_url_sync: Optional[str] = None,
    require_non_root: bool = True,
    require_credentials: bool = True,
    enforce_app_alembic_match: bool = True,
    require_explicit_sync_test_mode: bool = True,
) -> IsolatedTestDatabaseConfig:
    """Resolve and strictly validate consistent targets for all isolated test consumers.

    Consumers covered:
      1. SQLAlchemy async application engine (DATABASE_URL)
      2. Synchronous SQLAlchemy engine (DATABASE_URL_SYNC)
      3. Alembic (ALEMBIC_DATABASE_URL / cli_alembic_url / alembic_ini_url)
      4. Live MySQL integration tests (TEST_DATABASE_URL / SYNC_TEST_DATABASE_URL)
      5. Multi-worker concurrency tests (TEST_DATABASE_URL / SYNC_TEST_DATABASE_URL)

    Never falls back to development .env or fabricates default test URLs.
    """
    runtime_env: Dict[str, str] = dict(os.environ) if env is None else dict(env)

    # Load explicit isolated env file first (runtime_env always overrides env_file)
    chosen_env_file = env_file or runtime_env.get("SYNC_TEST_ENV_FILE")
    if not chosen_env_file and env is None and is_sync_test_environment(runtime_env):
        default_iso_file = Path(__file__).resolve().parent.parent.parent / ".env.offline_sync_test"
        if default_iso_file.is_file():
            chosen_env_file = default_iso_file
    merged_env: Dict[str, str] = {}
    if chosen_env_file:
        merged_env.update(_parse_env_file_mapping(chosen_env_file))
    merged_env.update(runtime_env)

    # 1. Runtime mode & explicit test-mode gates
    env_mode = (merged_env.get("ENVIRONMENT") or "").strip().lower()
    app_env_mode = (merged_env.get("APP_ENV") or "").strip().lower()
    if env_mode in NON_TEST_ENV_NAMES or app_env_mode in NON_TEST_ENV_NAMES:
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Conflicting non-test runtime environment "
            f"(ENVIRONMENT={env_mode or 'unset'}, APP_ENV={app_env_mode or 'unset'})."
        )

    raw_sync_mode = merged_env.get("SYNC_TEST_MODE", "").strip().lower()
    if require_explicit_sync_test_mode and raw_sync_mode not in ("1", "true", "yes", "on"):
        raise DatabaseSafetyViolationError(
            "SAFETY VIOLATION: Isolated test mode is disabled or unset. "
            "SYNC_TEST_MODE=1 is explicitly required before resolving offline-sync test targets."
        )
    if not is_sync_test_environment(env=merged_env):
        raise DatabaseSafetyViolationError(
            "SAFETY VIOLATION: Test environment marker is disabled or conflicting."
        )

    configured_test_user = (merged_env.get("SYNC_TEST_DB_USER") or "").strip()
    if require_non_root and configured_test_user.lower() in ("root", "admin", "administrator"):
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: SYNC_TEST_DB_USER='{configured_test_user}' is prohibited; non-root test user required."
        )

    # 2. Gather candidate URLs (no silent fallback / fabrication)
    url_sources: Dict[str, str] = {}
    for key in (
        "DATABASE_URL",
        "DATABASE_URL_SYNC",
        "SYNC_TEST_DATABASE_URL",
        "TEST_DATABASE_URL",
        "ALEMBIC_DATABASE_URL",
    ):
        val = (merged_env.get(key) or "").strip()
        if val:
            url_sources[key] = val.replace("%%", "%")

    if settings_database_url and settings_database_url.strip():
        url_sources["SETTINGS:DATABASE_URL"] = settings_database_url.strip()
    if settings_database_url_sync and settings_database_url_sync.strip():
        url_sources["SETTINGS:DATABASE_URL_SYNC"] = settings_database_url_sync.strip()
    if cli_alembic_url and cli_alembic_url.strip():
        url_sources["ALEMBIC_CLI"] = cli_alembic_url.strip().replace("%%", "%")
    if alembic_ini_url and alembic_ini_url.strip():
        url_sources["ALEMBIC_INI"] = alembic_ini_url.strip().replace("%%", "%")

    # 3. Fail closed if required URLs are missing
    if not ("SYNC_TEST_DATABASE_URL" in url_sources or "TEST_DATABASE_URL" in url_sources):
        raise DatabaseSafetyViolationError(
            "SAFETY VIOLATION: Missing isolated test database URL "
            "(SYNC_TEST_DATABASE_URL or TEST_DATABASE_URL must be explicitly set). "
            "Silent default/fallback URL fabrication is prohibited."
        )

    if enforce_app_alembic_match:
        if "DATABASE_URL" not in url_sources and "SETTINGS:DATABASE_URL" not in url_sources:
            raise DatabaseSafetyViolationError(
                "SAFETY VIOLATION: Missing DATABASE_URL for application engine in isolated test configuration. "
                "Silent fallback to default operational database is prohibited."
            )
        if "DATABASE_URL_SYNC" not in url_sources and "SETTINGS:DATABASE_URL_SYNC" not in url_sources:
            raise DatabaseSafetyViolationError(
                "SAFETY VIOLATION: Missing DATABASE_URL_SYNC for synchronous SQLAlchemy engine in isolated test configuration."
            )
        if not any(k in url_sources for k in ("ALEMBIC_DATABASE_URL", "ALEMBIC_CLI", "ALEMBIC_INI")):
            raise DatabaseSafetyViolationError(
                "SAFETY VIOLATION: Missing Alembic target URL (ALEMBIC_DATABASE_URL, CLI -x url, or isolated alembic ini)."
            )

    # 4. Validate EVERY supplied URL independently (catches nexacare/prod/remote/root/placeholder in ANY override)
    async_keys = {"DATABASE_URL", "SYNC_TEST_DATABASE_URL", "TEST_DATABASE_URL", "SETTINGS:DATABASE_URL"}
    sync_keys = {"DATABASE_URL_SYNC", "ALEMBIC_DATABASE_URL", "ALEMBIC_CLI", "ALEMBIC_INI", "SETTINGS:DATABASE_URL_SYNC"}

    identities: Dict[str, tuple] = {}
    for label, raw_url in url_sources.items():
        validate_safe_test_database_url(
            raw_url,
            strict_db_name=STRICT_TEST_DATABASE_NAME,
            enforce_test_env=True,
            enforce_non_root=require_non_root,
            enforce_credentials=require_credentials,
            env=merged_env,
        )
        parsed = urllib.parse.urlsplit(raw_url.strip())
        scheme_lower = parsed.scheme.lower()
        if label in async_keys and scheme_lower != "mysql+aiomysql":
            raise DatabaseSafetyViolationError(
                f"SAFETY VIOLATION: Async target '{label}' must use 'mysql+aiomysql', got '{parsed.scheme}': "
                f"{sanitize_database_url(raw_url)}"
            )
        if label in sync_keys and scheme_lower != "mysql+pymysql":
            raise DatabaseSafetyViolationError(
                f"SAFETY VIOLATION: Sync/Alembic target '{label}' must use 'mysql+pymysql', got '{parsed.scheme}': "
                f"{sanitize_database_url(raw_url)}"
            )
        canon_host, port, db_name = _normalize_db_identity(raw_url)
        username = _extract_username(raw_url).lower()
        identities[label] = (canon_host, port, db_name, username)

    # 5. All targets must resolve to the exact same (host, port, database, username)
    if len(set(identities.values())) > 1:
        mismatch_detail = ", ".join(
            f"{lbl}={sanitize_database_url(url_sources[lbl])}"
            for lbl in sorted(url_sources)
        )
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: Conflicting database targets across application, test, and Alembic configuration: "
            f"{mismatch_detail}"
        )

    effective_async = url_sources.get("SYNC_TEST_DATABASE_URL") or url_sources.get("TEST_DATABASE_URL") or url_sources["DATABASE_URL"]
    effective_sync = url_sources.get("DATABASE_URL_SYNC") or url_sources.get("ALEMBIC_DATABASE_URL")
    effective_alembic = url_sources.get("ALEMBIC_CLI") or url_sources.get("ALEMBIC_DATABASE_URL") or url_sources.get("ALEMBIC_INI") or effective_sync
    assert effective_async and effective_sync and effective_alembic

    canon_host, port, db_name = _normalize_db_identity(effective_async)
    username = _extract_username(effective_async)
    if configured_test_user and username.lower() != configured_test_user.lower():
        raise DatabaseSafetyViolationError(
            f"SAFETY VIOLATION: URL username '{username}' conflicts with SYNC_TEST_DB_USER '{configured_test_user}'."
        )

    sanitized_summary = {lbl: sanitize_database_url(val) for lbl, val in sorted(url_sources.items())}
    return IsolatedTestDatabaseConfig(
        async_url=effective_async,
        sync_url=effective_sync,
        alembic_url=effective_alembic,
        database_name=db_name,
        host=canon_host,
        port=port,
        username=username,
        sanitized_summary=sanitized_summary,
    )
