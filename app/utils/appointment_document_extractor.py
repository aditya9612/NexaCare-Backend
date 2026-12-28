import io
import os
import zipfile
from typing import Any

from PIL import Image, UnidentifiedImageError

from app.core.config import settings
from app.core.exceptions import BadRequestException
from app.utils.ocr import extract_text_from_image_bytes, extract_text_from_pdf_bytes

SUPPORTED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif", ".bmp"}
SUPPORTED_DOCUMENT_EXTENSIONS = {".pdf", ".docx", ".txt", ".xlsx"}
ALLOWED_EXTENSIONS = SUPPORTED_IMAGE_EXTENSIONS | SUPPORTED_DOCUMENT_EXTENSIONS

ALLOWED_MIME_BY_EXT: dict[str, set[str]] = {
    ".pdf": {"application/pdf"},
    ".png": {"image/png"},
    ".jpg": {"image/jpeg", "image/jpg"},
    ".jpeg": {"image/jpeg", "image/jpg"},
    ".webp": {"image/webp"},
    ".tiff": {"image/tiff", "image/x-tiff"},
    ".tif": {"image/tiff", "image/x-tiff"},
    ".bmp": {"image/bmp", "image/x-ms-bmp"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
    },
    ".xlsx": {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/octet-stream",
    },
    ".txt": {"text/plain"},
}

GEMINI_MIME_BY_EXT: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".tiff": "image/png",
    ".tif": "image/png",
    ".bmp": "image/png",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".txt": "text/plain",
}

MAX_ZIP_UNCOMPRESSED_BYTES = 25 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
MAX_OCR_PDF_PAGES = 15
MAX_EXTRACTED_TEXT_CHARS = 50_000


def validate_file_signature(file_ext: str, file_bytes: bytes) -> None:
    """Validates file magic bytes and structural container integrity."""
    if file_ext == ".pdf":
        if not file_bytes.lstrip().startswith(b"%PDF-"):
            raise BadRequestException("Invalid PDF file signature")
    elif file_ext == ".png":
        if not file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise BadRequestException("Invalid PNG file signature")
    elif file_ext in {".jpg", ".jpeg"}:
        if not file_bytes.startswith(b"\xff\xd8\xff"):
            raise BadRequestException("Invalid JPEG file signature")
    elif file_ext == ".webp":
        if not (len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP"):
            raise BadRequestException("Invalid WEBP file signature")
    elif file_ext in {".tiff", ".tif"}:
        if not (file_bytes.startswith(b"II*\x00") or file_bytes.startswith(b"MM\x00*")):
            raise BadRequestException("Invalid TIFF file signature")
    elif file_ext == ".bmp":
        if not file_bytes.startswith(b"BM"):
            raise BadRequestException("Invalid BMP file signature")
    elif file_ext in {".docx", ".xlsx"}:
        if not file_bytes.startswith(b"PK\x03\x04"):
            raise BadRequestException(f"Invalid {file_ext.upper()} archive signature")
        _validate_office_zip(file_ext, file_bytes)
    elif file_ext == ".txt":
        if b"\x00" in file_bytes:
            raise BadRequestException("Invalid TXT file: binary content detected")


def _validate_office_zip(file_ext: str, file_bytes: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise BadRequestException("Uploaded Office archive exceeds maximum entry count")
            total_uncompressed = sum(info.file_size for info in infos)
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise BadRequestException("Uploaded Office archive exceeds uncompressed size limit")
            names = set(zf.namelist())
            if file_ext == ".docx" and "word/document.xml" not in names:
                raise BadRequestException("Invalid DOCX file: missing word/document.xml")
            if file_ext == ".xlsx" and "xl/workbook.xml" not in names:
                raise BadRequestException("Invalid XLSX file: missing xl/workbook.xml")
            if any(name.endswith("vbaProject.bin") for name in names):
                raise BadRequestException("Macro-enabled Office files are not allowed")
    except BadRequestException:
        raise
    except zipfile.BadZipFile as exc:
        raise BadRequestException(f"Corrupted {file_ext.upper()} file") from exc


def validate_upload_metadata(filename: str, content_type: str | None, file_bytes: bytes, label: str) -> dict[str, Any]:
    clean_name = (filename or "").strip()
    file_ext = os.path.splitext(clean_name)[1].lower()
    if file_ext in {".doc", ".xls", ".docm", ".xlsm"}:
        raise BadRequestException(
            f"Unsupported legacy or macro-enabled format '{file_ext}'. Please upload PDF, DOCX, XLSX, TXT, PNG, JPG, JPEG, WEBP, TIFF, or BMP."
        )
    if file_ext not in ALLOWED_EXTENSIONS:
        raise BadRequestException(
            f"Invalid file type for {label}. Supported types: PDF, DOCX, XLSX, TXT, PNG, JPG, JPEG, WEBP, TIFF, BMP"
        )

    mime_norm = (content_type or "").lower().strip()
    if mime_norm not in ALLOWED_MIME_BY_EXT[file_ext]:
        raise BadRequestException(
            f"MIME type mismatch for {label}: '{mime_norm or 'unknown'}' does not match '{file_ext}'"
        )

    if not file_bytes:
        raise BadRequestException(f"Uploaded {label} file is empty")

    max_size_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(file_bytes) > max_size_bytes:
        raise BadRequestException(
            f"{label} file size exceeds limit of {settings.MAX_UPLOAD_SIZE_MB}MB"
        )

    validate_file_signature(file_ext, file_bytes)
    return {
        "filename": clean_name or f"{label}{file_ext}",
        "ext": file_ext,
        "mime_type": mime_norm,
        "gemini_mime_type": GEMINI_MIME_BY_EXT[file_ext],
        "file_size": len(file_bytes),
        "bytes": file_bytes,
    }


def extract_document_text_sync(file_ext: str, file_bytes: bytes) -> tuple[str, bytes | None, bool]:
    """
    Extracts text from supported Appointment OCR document formats.
    Returns (extracted_text, gemini_binary_bytes_or_none, supports_multimodal_binary).
    """
    if file_ext == ".pdf":
        import fitz

        doc = None
        try:
            doc = fitz.open(stream=file_bytes, filetype="pdf")
        except Exception as exc:
            raise BadRequestException("Corrupted or unreadable PDF document") from exc
        try:
            if getattr(doc, "needs_pass", False):
                raise BadRequestException("Password-protected PDF documents are not supported")
            if len(doc) == 0:
                raise BadRequestException("Uploaded PDF document has no pages")
            if len(doc) > MAX_OCR_PDF_PAGES:
                raise BadRequestException(f"PDF exceeds maximum supported page limit ({MAX_OCR_PDF_PAGES} pages)")
        finally:
            doc.close()

        text = extract_text_from_pdf_bytes(file_bytes)
        return _cap_text(text), file_bytes, True

    if file_ext in SUPPORTED_IMAGE_EXTENSIONS:
        try:
            with Image.open(io.BytesIO(file_bytes)) as img:
                img.verify()
        except (UnidentifiedImageError, Exception) as exc:
            raise BadRequestException("Corrupted or unreadable image file") from exc

        text = extract_text_from_image_bytes(file_bytes)
        binary_for_gemini = file_bytes
        if file_ext in {".tiff", ".tif", ".bmp"}:
            out = io.BytesIO()
            with Image.open(io.BytesIO(file_bytes)) as src_img:
                src_img.convert("RGB").save(out, format="PNG")
            binary_for_gemini = out.getvalue()
        return _cap_text(text), binary_for_gemini, True

    if file_ext == ".docx":
        from docx import Document

        try:
            doc = Document(io.BytesIO(file_bytes))
            parts: list[str] = []
            for p in doc.paragraphs:
                if p.text and p.text.strip():
                    parts.append(p.text.strip())
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            text = "\n".join(parts)
        except Exception as exc:
            raise BadRequestException("Corrupted or unreadable DOCX document") from exc
        return _cap_text(text), None, False

    if file_ext == ".xlsx":
        import openpyxl

        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
            lines: list[str] = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                lines.append(f"[Sheet: {sheet_name}]")
                for row in ws.iter_rows(values_only=True):
                    vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                    if vals:
                        lines.append(" | ".join(vals))
                    if sum(len(x) for x in lines) >= MAX_EXTRACTED_TEXT_CHARS:
                        break
                if sum(len(x) for x in lines) >= MAX_EXTRACTED_TEXT_CHARS:
                    break
            wb.close()
            text = "\n".join(lines)
        except Exception as exc:
            raise BadRequestException("Corrupted or unreadable XLSX document") from exc
        return _cap_text(text), None, False

    if file_ext == ".txt":
        try:
            text = file_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = file_bytes.decode("latin-1", errors="replace")
        return _cap_text(text), None, False

    raise BadRequestException(f"Unsupported file format: {file_ext}")


def _cap_text(text: str) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) > MAX_EXTRACTED_TEXT_CHARS:
        return cleaned[:MAX_EXTRACTED_TEXT_CHARS]
    return cleaned
