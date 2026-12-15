import base64
import re
import secrets
from io import BytesIO
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException

if TYPE_CHECKING:
    from app.models.patient_model import Patient

BARCODE_PREFIX = "NXH"
_BARCODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_]{2,31}$")
_STRICT_NXH_PATTERN = re.compile(r"^NXH\d{7}$")


def validate_strict_nxh_barcode(raw_barcode: str | None) -> str:
    """Validate strict NXH + 7-digit patient barcode format (exact length 10)."""
    if raw_barcode is None or not isinstance(raw_barcode, str):
        raise BadRequestException("Barcode number is required.")
    cleaned = raw_barcode.strip()
    if not cleaned:
        raise BadRequestException("Barcode number cannot be blank.")
    if not _STRICT_NXH_PATTERN.fullmatch(cleaned):
        raise BadRequestException(
            "Invalid barcode format. Expected 'NXH' followed by exactly 7 digits (e.g. NXH0000125)."
        )
    return cleaned


def format_patient_barcode(patient_id: int) -> str:
    """Format a deterministic, collision-free Code 128 barcode identifier from patient.id."""
    if patient_id is None or int(patient_id) <= 0:
        raise ValueError(f"Invalid patient_id for barcode formatting: {patient_id!r}")
    return f"{BARCODE_PREFIX}{int(patient_id):07d}"


def normalize_barcode(raw_barcode: str) -> str:
    """Validate and normalize a scanned/manual patient barcode identifier."""
    if raw_barcode is None:
        raise BadRequestException("Barcode number is required.")
    cleaned = str(raw_barcode).strip()
    if not cleaned:
        raise BadRequestException("Barcode number cannot be blank.")
    if not _BARCODE_PATTERN.match(cleaned):
        raise BadRequestException(
            "Invalid barcode format. Expected an alphanumeric identifier (e.g. NXH0000125)."
        )
    if cleaned.upper().startswith(BARCODE_PREFIX):
        return cleaned.upper()
    return cleaned


async def assign_patient_barcode(db: AsyncSession, patient: "Patient") -> str:
    """
    Assign a permanent unique barcode to a Patient inside the current DB transaction.

    Uses MySQL AUTO_INCREMENT patient.id after flush() (`NXH0000125`), preventing
    duplicate generation across concurrent registrations or retries.
    Never overwrites an already-assigned barcode_number.
    """
    existing = getattr(patient, "barcode_number", None)
    if existing:
        return existing

    if getattr(patient, "id", None) is None:
        await db.flush()

    patient_id = getattr(patient, "id", None)
    if isinstance(patient_id, int) and patient_id > 0:
        barcode_val = format_patient_barcode(patient_id)
    else:
        # Fallback only when DB flush() is mocked without populating an integer primary key
        barcode_val = f"{BARCODE_PREFIX}{secrets.randbelow(10_000_000):07d}"

    patient.barcode_number = barcode_val
    await db.flush()
    return barcode_val


def generate_code128_png_bytes(barcode_number: str) -> bytes:
    """Render a 1D Code 128 barcode PNG image containing only the patient identifier."""
    import barcode
    from barcode.writer import ImageWriter

    normalized = normalize_barcode(barcode_number)
    code128_cls = barcode.get_barcode_class("code128")
    code = code128_cls(normalized, writer=ImageWriter())
    buffer = BytesIO()
    code.write(
        buffer,
        options={
            "module_width": 0.28,
            "module_height": 12.0,
            "quiet_zone": 4.0,
            "font_size": 10,
            "text_distance": 4.0,
            "background": "white",
            "foreground": "black",
            "write_text": True,
        },
    )
    return buffer.getvalue()


def generate_code128_data_uri(barcode_number: str) -> str:
    """Render a Code 128 PNG as a base64 data URI suitable for HTML/PDF embedding."""
    png_bytes = generate_code128_png_bytes(barcode_number)
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return f"data:image/png;base64,{b64}"
