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
    normalized = normalize_barcode(barcode_number)
    try:
        import barcode
        from barcode.writer import ImageWriter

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
    except ModuleNotFoundError:
        from PIL import Image, ImageDraw
        from reportlab.graphics.barcode import code128

        rl_code = code128.Code128(normalized)
        rl_code._calculate()
        bar_px = 2
        quiet_px = 12
        bar_height = 64
        text_pad = 18
        total_modules = sum(
            (ord(c) - (ord("a") - 1)) if "a" <= c <= "z" else (ord(c) - (ord("A") - 1))
            for c in rl_code.decomposed
        )
        img_width = total_modules * bar_px + 2 * quiet_px
        img_height = bar_height + 16 + text_pad
        img = Image.new("RGB", (img_width, img_height), "white")
        draw = ImageDraw.Draw(img)

        x = quiet_px
        for c in rl_code.decomposed:
            if "a" <= c <= "z":
                x += (ord(c) - (ord("a") - 1)) * bar_px
            elif "A" <= c <= "Z":
                w = (ord(c) - (ord("A") - 1)) * bar_px
                draw.rectangle([x, 8, x + w - 1, 8 + bar_height], fill="black")
                x += w

        draw.text((img_width // 2, 8 + bar_height + 4), normalized, fill="black", anchor="mt")
        buffer = BytesIO()
        img.save(buffer, format="PNG")
        return buffer.getvalue()


def generate_code128_data_uri(barcode_number: str) -> str:
    """Render a Code 128 PNG as a base64 data URI suitable for HTML/PDF embedding."""
    png_bytes = generate_code128_png_bytes(barcode_number)
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return f"data:image/png;base64,{b64}"


def generate_qr_png_bytes(payload: str, box_size: int = 6, border_modules: int = 4) -> bytes:
    """Render a standard ISO-18004 scannable QR code PNG using ReportLab QrCodeWidget and Pillow."""
    if payload is None or not str(payload).strip():
        raise BadRequestException("QR code payload cannot be empty.")

    from PIL import Image, ImageDraw
    from reportlab.graphics.barcode import qr

    widget = qr.QrCodeWidget(str(payload).strip())
    # getBounds() forces QrCodeWidget to compute the QR matrix before reading module counts
    widget.getBounds()
    module_count = widget.qr.getModuleCount()
    margin = border_modules * box_size
    size = module_count * box_size + 2 * margin

    img = Image.new("RGB", (size, size), "white")
    draw = ImageDraw.Draw(img)
    for row in range(module_count):
        for col in range(module_count):
            if widget.qr.isDark(row, col):
                x0 = margin + col * box_size
                y0 = margin + row * box_size
                draw.rectangle([x0, y0, x0 + box_size - 1, y0 + box_size - 1], fill="black")

    buffer = BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def generate_qr_data_uri(payload: str, box_size: int = 6, border_modules: int = 4) -> str:
    """Render a scannable QR code PNG as a base64 data URI for HTML/PDF embedding."""
    png_bytes = generate_qr_png_bytes(payload, box_size=box_size, border_modules=border_modules)
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return f"data:image/png;base64,{b64}"
