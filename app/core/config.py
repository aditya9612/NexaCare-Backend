import os
from functools import lru_cache
from pathlib import Path
from typing import Any, List

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Resolve .env relative to the project root (NexaCare-Backend/), not process cwd.
# Supports .env.<environment> overrides (e.g. .env.development, .env.testing, .env.production)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_env_files(
    env_override: str | None = None,
    isolated_env_file: str | Path | None = None,
) -> tuple[str, ...]:
    """
    Determine which environment files to load in pydantic-settings precedence order.
    Note: in pydantic-settings, LATER paths in env_file override EARLIER paths.
    Priority (lowest to highest dotenv):
      1. .env (base development configuration, if exists)
      2. .env.<environment> (environment override, e.g. .env.testing, if exists)
      3. Isolated sync test file (SYNC_TEST_ENV_FILE or .env.offline_sync_test when active)
    OS environment variables always take highest precedence over all dotenv files.
    """
    if isolated_env_file is not None:
        iso_path = Path(isolated_env_file)
        if not iso_path.is_absolute():
            iso_path = _PROJECT_ROOT / iso_path
        return (str(iso_path),)

    env = (env_override or os.environ.get("ENVIRONMENT") or os.environ.get("APP_ENV") or "").strip().lower()
    if not env:
        dot_env_path = _PROJECT_ROOT / ".env"
        if dot_env_path.is_file():
            try:
                with open(dot_env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip().upper()
                        if k in ("ENVIRONMENT", "APP_ENV"):
                            cleaned_val = v.strip().strip("'\"").lower()
                            if cleaned_val:
                                env = cleaned_val
                                break
            except Exception:
                pass
    if not env:
        env = "development"

    candidates: list[Path] = [_PROJECT_ROOT / ".env"]
    env_specific = _PROJECT_ROOT / f".env.{env}"
    if env_specific not in candidates:
        candidates.append(env_specific)

    sync_test_mode = os.environ.get("SYNC_TEST_MODE", "").strip().lower() in ("1", "true", "yes", "on")
    sync_test_env_file = (os.environ.get("SYNC_TEST_ENV_FILE") or "").strip()
    if sync_test_env_file:
        p = Path(sync_test_env_file)
        if not p.is_absolute():
            p = _PROJECT_ROOT / p
        candidates.append(p)
    elif sync_test_mode or env in ("test", "testing"):
        iso_default = _PROJECT_ROOT / ".env.offline_sync_test"
        if iso_default.is_file():
            candidates.append(iso_default)

    resolved = [str(p) for p in candidates if p.is_file()]
    return tuple(resolved) if resolved else (str(_PROJECT_ROOT / ".env"),)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_resolve_env_files(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "NexaCare HMS"
    ENVIRONMENT: str = "development"
    APP_ENV: str = "development"
    DEBUG: bool = True

    # Environment-based OTP & PIN settings
    TESTING_OTP: str = "123456"
    TESTING_PIN: str = "1234"
    PIN_MAX_ATTEMPTS: int = 5
    PIN_LOCKOUT_MINUTES: int = 15
    ENABLE_EMAIL_OTP: bool = False
    SQLALCHEMY_ECHO: bool = True
    API_V1_PREFIX: str = "/api/v1"

    # Feature flag to enable/disable the Settings module gracefully.
    ENABLE_SETTINGS: bool = True
    ENABLE_DEV_RBAC_SEED: bool = False

    # TOTP / 2FA Configuration
    TOTP_ENCRYPTION_KEY: str | None = None
    ENABLE_2FA_FEATURE: bool = False

    
    DATABASE_URL: str = "mysql+aiomysql://nexauser:nexa123@localhost/nexacare"
    DATABASE_URL_SYNC: str = "mysql+pymysql://nexauser:nexa123@localhost/nexacare"

    # Isolated Offline-Sync test configuration markers (disabled / unset by default)
    SYNC_TEST_MODE: bool = False
    SYNC_TEST_ENV_FILE: str | None = None
    SYNC_TEST_DB_USER: str | None = None
    SYNC_TEST_DATABASE_URL: str | None = None
    TEST_DATABASE_URL: str | None = None
    ALEMBIC_DATABASE_URL: str | None = None

    



   

    SECRET_KEY: str = "change-me"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    REDIS_URL: str = "redis://localhost:6379/0"

    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = Field(
        default="",
        validation_alias=AliasChoices("SMTP_USERNAME", "SMTP_USER"),
    )
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = Field(
        default="",
        validation_alias=AliasChoices("SMTP_FROM_EMAIL", "SMTP_FROM"),
    )
    LEGACY_SMTP_USER: str = Field(default="", validation_alias="SMTP_USER", exclude=True)
    LEGACY_SMTP_FROM: str = Field(default="", validation_alias="SMTP_FROM", exclude=True)

    SMS_API_KEY: str = ""
    WHATSAPP_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_EMBEDDING_MODEL: str = "text-embedding-3-small"

    GEMINI_API_KEY: str = ""

    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    AWS_REGION: str = "us-east-1"
    AWS_STORAGE_BUCKET_NAME: str = ""  

    TESSERACT_CMD: str = r""   

    # Sarvam AI TTS / voice cloning (local + production voice agent prompts)
    # Cloned voice (SHIRISH): set SARVAM_VOICE_ID to Studio voice UUID (voice_id).
    # Built-in voice fallback: set SARVAM_SPEAKER to lowercase name (e.g. ratan).
    # Prefer VOICE_ID when both are set.
    VOICE_CLONE_ENABLED: bool = True
    SARVAM_API_KEY: str = ""
    SARVAM_VOICE_ID: str = ""  # Studio clone UUID, e.g. 27c4beed-27c5-4623-aabc-62339e9e40fa
    SARVAM_SPEAKER: str = ""  # built-in speaker name for public /text-to-speech (lowercase)
    # Optional browser session Cookie header if Studio synthesize requires login auth.
    SARVAM_STUDIO_COOKIE: str = ""
    SARVAM_TTS_MODEL: str = "bulbul:v3"
    SARVAM_TTS_CODEC: str = "mp3"  # mp3 | wav (Twilio <Play> supports both)
    SARVAM_TTS_SAMPLE_RATE: int = 16000  # telephony-friendly
    SARVAM_TTS_PACE: float = 1.0
    SARVAM_TTS_TIMEOUT_SECONDS: float = 30.0
    SARVAM_TTS_CACHE_DIR: str = "app/uploads/voice-cache"
    SARVAM_CLONE_MAX_CHARS: int = 1000  # Studio: cloned voices support up to 1000 chars/line

    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_PHONE_NUMBER: str = ""
    TWILIO_WHATSAPP_NUMBER: str = ""
    TWILIO_TEST_TO_NUMBER: str = Field(
        default="",
        validation_alias=AliasChoices("TWILIO_TEST_TO_NUMBER", "TWILIO_TO_NUMBER"),
    )

    # Exotel (India-primary telephony). Per-hospital overrides live in HospitalVoiceConfig.
    EXOTEL_SID: str = "shekrulabsindia1"
    EXOTEL_API_KEY: str = "db788244d602b810de29398f921ea8124bf2193a45ef557c"
    EXOTEL_API_TOKEN: str = "424d15729be1e02b75b1dce39aab9d9570d8bdb6735db6f7"
    EXOTEL_SUBDOMAIN: str = "api.exotel.com"
    EXOTEL_PHONE_NUMBER: str = "02048565100"
    EXOTEL_WHATSAPP_NUMBER: str = "09513886363"
    EXOTEL_WEBHOOK_SECRET: str = ""
    DEFAULT_TELEPHONY_PROVIDER: str = "exotel"
    # When true, skip Twilio/Exotel signature checks (local tests only).
    SKIP_VOICE_WEBHOOK_AUTH: bool = False


    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""

    CHAT_SESSION_TTL_SECONDS: int = 3600
    ANALYTICS_CACHE_TTL_SECONDS: int = 300
    LAB_PENDING_TEST_THRESHOLD_HOURS: int = 24
    DOCTOR_APPOINTMENT_REMINDER_MINUTES: int = 30
    MEDICATION_REMINDER_MINUTES: int = 15
    CHAT_RATE_LIMIT_PER_MINUTE: int = 30

    # Rate Limiting Configuration (Unified 50 req/sec for all APIs)
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_SECOND: int = 50
    RATE_LIMIT_DEFAULT_PER_MINUTE: int = 10
    RATE_LIMIT_AUTHENTICATED_PER_MINUTE: int = 120
    RATE_LIMIT_ANONYMOUS_PER_MINUTE: int = 60
    RATE_LIMIT_FAIL_OPEN: bool = True
    TRUSTED_PROXIES: List[str] = ["127.0.0.1", "::1", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]

    # Authentication Specific Rate Limits
    RATE_LIMIT_LOGIN_TARGET_LIMIT: int = 5
    RATE_LIMIT_LOGIN_TARGET_WINDOW: int = 60
    RATE_LIMIT_LOGIN_IP_LIMIT: int = 20
    RATE_LIMIT_LOGIN_IP_WINDOW: int = 60

    RATE_LIMIT_OTP_SEND_TARGET_LIMIT: int = 3
    RATE_LIMIT_OTP_SEND_TARGET_WINDOW: int = 600
    RATE_LIMIT_OTP_SEND_IP_LIMIT: int = 10
    RATE_LIMIT_OTP_SEND_IP_WINDOW: int = 3600
    RATE_LIMIT_OTP_COOLDOWN_SECONDS: int = 60

    RATE_LIMIT_OTP_VERIFY_TARGET_LIMIT: int = 5
    RATE_LIMIT_OTP_VERIFY_TARGET_WINDOW: int = 600
    RATE_LIMIT_OTP_VERIFY_IP_LIMIT: int = 20
    RATE_LIMIT_OTP_VERIFY_IP_WINDOW: int = 3600

    RATE_LIMIT_RESET_TARGET_LIMIT: int = 5
    RATE_LIMIT_RESET_TARGET_WINDOW: int = 600
    RATE_LIMIT_RESET_IP_LIMIT: int = 10
    RATE_LIMIT_RESET_IP_WINDOW: int = 3600

    RATE_LIMIT_REFRESH_SESSION_LIMIT: int = 10
    RATE_LIMIT_REFRESH_SESSION_WINDOW: int = 60
    RATE_LIMIT_REFRESH_IP_LIMIT: int = 30
    RATE_LIMIT_REFRESH_IP_WINDOW: int = 60

    # Telemetry Specific Limits
    RATE_LIMIT_ICU_PER_SECOND: int = 10
    RATE_LIMIT_ICU_PER_MINUTE: int = 600

    # Export & Download Limits
    RATE_LIMIT_EXPORT_PER_MINUTE: int = 10
    RATE_LIMIT_DOWNLOAD_PER_MINUTE: int = 10

    # AI Chat & Concurrency Limits
    RATE_LIMIT_AI_CHAT_MAX_CONCURRENCY: int = 5
    RATE_LIMIT_VOICE_WEBHOOK_PER_MINUTE: int = 120

    # 2FA Verification Limits
    RATE_LIMIT_2FA_TARGET_LIMIT: int = 5
    RATE_LIMIT_2FA_IP_LIMIT: int = 20
    RATE_LIMIT_2FA_WINDOW: int = 300
    VOICE_CONFIG_CACHE_TTL_SECONDS: int = 600
    VOICE_FAQ_CACHE_TTL_SECONDS: int = 600
    VOICE_FAQ_QUERY_CACHE_TTL_SECONDS: int = 300
    VOICE_FAQ_VECTOR_CACHE_TTL_SECONDS: int = 600
    VOICE_AI_CONFIDENCE_THRESHOLD: float = 0.65
    # FAQ RAG confidence gates (FAQ path only — does not affect booking)
    FAQ_CONFIDENCE_ANSWER: float = 0.90
    FAQ_CONFIDENCE_CLARIFY: float = 0.70
    # Phase 6: multi-turn FAQ, FAQ↔Booking switching, goodbye flow (default OFF)
    VOICE_PHASE6_ENABLED: bool = False
    # Dev-only: when True AND APP_ENV is not production, unresolved inbound DID may use
    # the sole active hospital_voice_config. Never enable in production.
    VOICE_SINGLE_HOSPITAL_DEV_FALLBACK: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "VOICE_SINGLE_HOSPITAL_DEV_FALLBACK",
            "DEVELOPMENT_SINGLE_HOSPITAL",
        ),
    )

    # Public URL for Twilio/Exotel webhooks (use ngrok in local dev)
    PUBLIC_BASE_URL: str = "http://localhost:8000"
    # When false (default), do not start pyngrok inside uvicorn lifespan.
    # Prefer: run `ngrok http 8000` in a separate terminal and set PUBLIC_BASE_URL.
    ENABLE_NGROK_TUNNEL: bool = False
    NGROK_AUTH_TOKEN: str = ""

    # Hospital info surfaced in FAQ / chatbot prompts
    HOSPITAL_NAME: str = "NesaCare Hospital"
    HOSPITAL_HOURS: str = "Mon-Sat 8:00 AM - 8:00 PM"
    HOSPITAL_LOCATION: str = "123 Healthcare Avenue"
    HOSPITAL_CONTACT: str = "+1-800-NESACARE"

    # Voice reminders: schedule calls this many hours before appointment
    VOICE_REMINDER_HOURS_BEFORE: int = 24

    UPLOAD_DIR: str = "app/uploads"
    MAX_UPLOAD_SIZE_MB: int = 10

    # VAPID Keys for Web Push
    VAPID_PRIVATE_KEY: str = ""
    VAPID_PUBLIC_KEY: str = ""
    VAPID_CLAIM_EMAIL: str = "mailto:admin@nexacare.com"

    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://localhost:5173",
        "https://nexacaresuperadmin.netlify.app",
        "https://nexacare360.netlify.app",
    ]

    OTP_EXPIRE_MINUTES: int = 10
    OTP_MAX_ATTEMPTS: int = 5
    # Dev helper: if set, this OTP always works in non-production envs.
    STATIC_OTP_CODE: str = ""

    # Create a default Super Admin on startup if that email is not registered yet.
    # Override SEED_SUPER_ADMIN_PASSWORD in production.
    SEED_SUPER_ADMIN: bool = True
    SEED_SUPER_ADMIN_EMAIL: str = "admin@nesacare1234.com"
    SEED_SUPER_ADMIN_PASSWORD: str = "admin@1234"
    # When true, always re-hash bootstrap admin password from SEED_SUPER_ADMIN_PASSWORD on startup
    # (use once to fix a bad row, or in dev). Ignored when APP_ENV is production unless you set this.
    SEED_SUPER_ADMIN_RESYNC_PASSWORD: bool = False

    # Allow Super Admin / Hospital Admin via POST /auth/register (disable in production).
    ALLOW_ADMIN_SELF_REGISTER: bool = True

    # ICU telemetry ingestion limits
    ICU_TELEMETRY_ECG_MAX_SAMPLES: int = 1000
    ICU_TELEMETRY_HISTORY_DEFAULT_HOURS: int = 24
    ICU_TELEMETRY_HISTORY_MAX_DAYS: int = 7

    # System Configuration (Telemetry)
    NETWORK_NODE: str | None = None
    PLATFORM_VERSION: str | None = None
    HIPAA_ENFORCED: bool | None = None

    # Subscription & Razorpay Payment Configuration
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""
    SUBSCRIPTION_CACHE_TTL_SECONDS: int = 30




    @model_validator(mode="before")
    @classmethod
    def _sync_legacy_env_fields(cls, values: Any) -> Any:
        if isinstance(values, dict):
            env_val = values.get("ENVIRONMENT")
            app_env_val = values.get("APP_ENV")
            resolved_env = None
            if env_val and str(env_val).lower() != "development":
                resolved_env = str(env_val)
            elif app_env_val and str(app_env_val).lower() != "development":
                resolved_env = str(app_env_val)
            elif env_val:
                resolved_env = str(env_val)
            elif app_env_val:
                resolved_env = str(app_env_val)

            if resolved_env:
                values["ENVIRONMENT"] = resolved_env
                values["APP_ENV"] = resolved_env
            user = values.get("SMTP_USERNAME") or values.get("SMTP_USER")
            if user is not None:
                values["SMTP_USERNAME"] = str(user)
            from_mail = values.get("SMTP_FROM_EMAIL") or values.get("SMTP_FROM")
            if from_mail is not None:
                values["SMTP_FROM_EMAIL"] = str(from_mail)
        return values

    @model_validator(mode="after")
    def _sync_environment_after(self) -> "Settings":
        if self.ENVIRONMENT != "development" and self.APP_ENV == "development":
            object.__setattr__(self, "APP_ENV", self.ENVIRONMENT)
        elif self.APP_ENV != "development" and self.ENVIRONMENT == "development":
            object.__setattr__(self, "ENVIRONMENT", self.APP_ENV)
        if not (self.SMTP_USERNAME or "").strip() and (self.LEGACY_SMTP_USER or "").strip():
            object.__setattr__(self, "SMTP_USERNAME", self.LEGACY_SMTP_USER.strip())
        if not (self.SMTP_FROM_EMAIL or "").strip() and (self.LEGACY_SMTP_FROM or "").strip():
            object.__setattr__(self, "SMTP_FROM_EMAIL", self.LEGACY_SMTP_FROM.strip())
        return self

    @property
    def SMTP_USER(self) -> str:
        return self.SMTP_USERNAME

    @property
    def SMTP_FROM(self) -> str:
        return self.SMTP_FROM_EMAIL

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() in ("production", "prod")

    @property
    def is_testing(self) -> bool:
        return self.ENVIRONMENT.lower() in ("testing", "test")

    @property
    def is_development(self) -> bool:
        return self.ENVIRONMENT.lower() in ("development", "dev", "local")


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_isolated_settings(env_file: str | Path) -> Settings:
    """Load an isolated Settings instance strictly from env_file + process env (never dev .env)."""
    iso_path = Path(env_file)
    if not iso_path.is_absolute():
        iso_path = _PROJECT_ROOT / iso_path
    return Settings(_env_file=str(iso_path), _env_file_encoding="utf-8")


def create_fresh_settings() -> Settings:
    """Instantiate Settings re-evaluating runtime os.environ and env file resolution dynamically."""
    return Settings(_env_file=_resolve_env_files(), _env_file_encoding="utf-8")


settings = get_settings()

