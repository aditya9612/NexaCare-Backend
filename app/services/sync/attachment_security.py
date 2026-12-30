"""Security utilities for offline clinical attachment upload, storage, and download.
Enforces strict UUID format, extension & MIME allowlists, server-generated storage keys,
canonical path containment, and symlink rejection.
"""
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

ALLOWED_ATTACHMENT_ROOT = Path("secure_uploads").resolve()

ALLOWED_MIME_TYPES = {
    "image/jpeg": {".jpg", ".jpeg"},
    "image/png": {".png"},
    "image/webp": {".webp"},
    "application/pdf": {".pdf"},
}

UUID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")


def validate_attachment_uuid(attachment_uuid: str) -> str:
    """Rejects path traversal, slashes, percent-encoding, and non-ID strings."""
    if not attachment_uuid or not isinstance(attachment_uuid, str):
        raise ValueError("attachment_uuid is required")
    cleaned = attachment_uuid.strip()
    if any(tok in cleaned for tok in ("..", "/", "\\", "%", "\x00")):
        raise ValueError("Invalid characters in attachment_uuid")
    if not UUID_PATTERN.match(cleaned):
        raise ValueError("attachment_uuid must be 8-64 alphanumeric, hyphen, or underscore characters")
    return cleaned


def sanitize_display_filename(filename: Optional[str]) -> str:
    """Strips directory components and unsafe characters while keeping original basename."""
    raw = (filename or "attachment.bin").replace("\\", "/")
    base = os.path.basename(raw).strip()
    if not base or base in (".", ".."):
        return "attachment.bin"
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return cleaned[:200] or "attachment.bin"


def validate_attachment_mime_and_ext(mime_type: str, filename: str) -> Tuple[str, str]:
    """Validates MIME type and file extension against strict clinical allowlist."""
    norm_mime = (mime_type or "").split(";")[0].strip().lower()
    if norm_mime not in ALLOWED_MIME_TYPES:
        raise ValueError(
            f"Unsupported attachment MIME type '{norm_mime}'. "
            f"Allowed: {sorted(ALLOWED_MIME_TYPES.keys())}"
        )
    safe_name = sanitize_display_filename(filename)
    _, ext = os.path.splitext(safe_name.lower())
    allowed_exts = ALLOWED_MIME_TYPES[norm_mime]
    if ext not in allowed_exts:
        raise ValueError(
            f"File extension '{ext or '[none]'}' does not match MIME type '{norm_mime}'. "
            f"Expected one of {sorted(allowed_exts)}"
        )
    return norm_mime, safe_name


def validate_attachment_magic_bytes(mime_type: str, header_bytes: bytes) -> None:
    """Verifies binary file header matches the declared clinical MIME type (anti-polyglot/spoof)."""
    if not header_bytes:
        raise ValueError("Empty attachment file content")
    norm_mime = (mime_type or "").split(";")[0].strip().lower()
    if norm_mime == "image/jpeg":
        if not header_bytes.startswith(b"\xff\xd8\xff"):
            raise ValueError("Invalid JPEG file signature")
    elif norm_mime == "image/png":
        if not header_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Invalid PNG file signature")
    elif norm_mime == "image/webp":
        if not (len(header_bytes) >= 12 and header_bytes[:4] == b"RIFF" and header_bytes[8:12] == b"WEBP"):
            raise ValueError("Invalid WEBP file signature")
    elif norm_mime == "application/pdf":
        if not header_bytes.startswith(b"%PDF-"):
            raise ValueError("Invalid PDF file signature")
    else:
        raise ValueError(f"Unsupported MIME type for signature check: {norm_mime}")


@dataclass(frozen=True)
class AttachmentScanOutcome:
    """Result of trusted server-side attachment malware scan."""
    clean: bool
    scanner_available: bool
    status: str
    detail: str = ""


def unavailable_malware_scanner(_file_path: Path) -> AttachmentScanOutcome:
    """Fail-closed default scanner when no ClamAV/malware daemon is installed or configured."""
    return AttachmentScanOutcome(
        clean=False,
        scanner_available=False,
        status="SCANNER_UNAVAILABLE",
        detail="Automated malware scanner (ClamAV/clamd) unavailable; retaining quarantined state.",
    )


class ClamAVInstreamScanner:
    """Zero-dependency ClamAV clamd TCP INSTREAM protocol client (fail-closed).

    Never marks a file clean unless clamd explicitly replies ``stream: OK``.
    """

    is_trusted_production_scanner = True

    def __init__(self, host: Optional[str] = None, port: int = 3310, timeout: float = 10.0):
        self.host = (host or os.getenv("CLAMD_HOST") or "").strip()
        try:
            self.port = int(os.getenv("CLAMD_PORT") or port)
        except ValueError:
            self.port = port
        self.timeout = timeout

    def __call__(self, file_path: Path) -> AttachmentScanOutcome:
        if not self.host:
            return unavailable_malware_scanner(file_path)

        import socket
        import struct

        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(b"zINSTREAM\0")
                with open(file_path, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        sock.sendall(struct.pack("!I", len(chunk)) + chunk)
                sock.sendall(struct.pack("!I", 0))
                chunks = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
            response = b"".join(chunks).decode("utf-8", errors="replace").strip("\x00 \r\n")
        except OSError as exc:
            return AttachmentScanOutcome(
                clean=False,
                scanner_available=False,
                status="SCANNER_UNAVAILABLE",
                detail=f"Unable to reach clamd daemon: {exc}",
            )

        if response.endswith("OK") and "FOUND" not in response and "ERROR" not in response:
            return AttachmentScanOutcome(
                clean=True,
                scanner_available=True,
                status="CLEAN",
                detail=response,
            )
        if "FOUND" in response:
            return AttachmentScanOutcome(
                clean=False,
                scanner_available=True,
                status="INFECTED",
                detail=response,
            )
        return AttachmentScanOutcome(
            clean=False,
            scanner_available=True,
            status="SCANNER_ERROR",
            detail=response or "Unexpected empty clamd response",
        )


def get_default_malware_scanner():
    """Returns ClamAVInstreamScanner when CLAMD_HOST is configured, else fail-closed stub."""
    if (os.getenv("CLAMD_HOST") or "").strip():
        return ClamAVInstreamScanner()
    return unavailable_malware_scanner


def is_production_like_environment() -> bool:
    """Checks both Settings and process env for production/staging indicators."""
    env_candidates = [
        (os.getenv("ENVIRONMENT") or "").strip().lower(),
        (os.getenv("APP_ENV") or "").strip().lower(),
    ]
    try:
        from app.core.config import settings
        env_candidates.extend([
            (getattr(settings, "ENVIRONMENT", "") or "").strip().lower(),
            (getattr(settings, "APP_ENV", "") or "").strip().lower(),
        ])
    except Exception:
        pass
    return any(v in ("production", "prod", "staging", "stage") for v in env_candidates)


def ensure_scanner_allowed_for_environment(scanner: Optional[object]) -> None:
    """Blocks mocked or test-only malware scanners in production/staging configurations."""
    if scanner is None or scanner is unavailable_malware_scanner:
        return
    if not is_production_like_environment():
        return

    from unittest.mock import NonCallableMock
    if isinstance(scanner, NonCallableMock) or getattr(scanner, "is_test_mock", False) is True:
        raise PermissionError(
            "SECURITY VIOLATION: Mock/test malware scanner cannot be used in production or staging environments."
        )
    if getattr(scanner, "is_trusted_production_scanner", False) is not True:
        raise PermissionError(
            "SECURITY VIOLATION: Unverified callable scanner is prohibited in production or staging environments."
        )


def generate_server_storage_path(hospital_id: int, ext: str) -> Tuple[str, Path]:
    """Generates a server-controlled storage path guaranteed inside ALLOWED_ATTACHMENT_ROOT."""
    if not isinstance(hospital_id, int) or hospital_id <= 0:
        raise ValueError("Invalid hospital_id for secure storage")
    clean_ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    if not re.match(r"^\.[a-z0-9]{1,8}$", clean_ext):
        raise ValueError("Invalid file extension")

    tenant_dir = (ALLOWED_ATTACHMENT_ROOT / f"tenant_{hospital_id}").resolve()
    if not tenant_dir.is_relative_to(ALLOWED_ATTACHMENT_ROOT):
        raise ValueError("Storage tenant directory escaped root")

    server_file_key = f"{uuid.uuid4().hex}{clean_ext}"
    full_path = (tenant_dir / server_file_key).resolve()
    if not full_path.is_relative_to(tenant_dir):
        raise ValueError("Generated storage path escaped tenant root")

    rel_path = full_path.relative_to(ALLOWED_ATTACHMENT_ROOT.parent).as_posix()
    return rel_path, full_path


def resolve_and_verify_attachment_path(stored_path: str, hospital_id: int) -> Path:
    """Verifies canonical containment within tenant root and rejects symlinks."""
    if not stored_path:
        raise ValueError("Empty attachment path")
    tenant_dir = (ALLOWED_ATTACHMENT_ROOT / f"tenant_{hospital_id}").resolve()
    candidate = Path(stored_path)
    if candidate.is_absolute():
        # Legacy compatibility check: still must resolve strictly under tenant_dir
        resolved = candidate.resolve()
    else:
        resolved = (ALLOWED_ATTACHMENT_ROOT.parent / candidate).resolve()

    if not resolved.is_relative_to(tenant_dir):
        raise ValueError("Security violation: Attachment path escapes tenant storage root")

    if resolved.is_symlink() or (candidate.exists() and os.path.islink(str(candidate))):
        raise ValueError("Security violation: Symlink attachments are prohibited")

    return resolved
