import asyncio
import json
import logging
import os
from io import BytesIO
from typing import Any
from uuid import uuid4

import aiofiles
from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.constants import AppointmentOcrDocumentType, AppointmentOcrStatus
from app.core.exceptions import BadRequestException, NotFoundException
from app.models.appointment_ocr_model import AppointmentOcrDocument, AppointmentOcrExtraction
from app.repositories.audit_repository import AuditRepository
from app.repositories.department_repository import DepartmentRepository
from app.repositories.doctor_repository import DoctorRepository
from app.repositories.patient_repository import PatientRepository
from app.schemas.appointment_ocr_schema import (
    AppointmentOcrCandidate,
    AppointmentOcrConflict,
    AppointmentOcrDocumentSummary,
    AppointmentOcrExtractResponse,
    AppointmentOcrMatchedEntities,
    AppointmentOcrReviewRequest,
    ExtractedPrescriptionFields,
    ExtractedReferralFields,
)
from app.utils.ocr import extract_text_from_image_bytes, extract_text_from_pdf_bytes
from app.utils.s3 import upload_file_to_s3

logger = logging.getLogger("nexacare.appointment.ocr")

ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}
ALLOWED_MIME_BY_EXT = {
    ".pdf": {"application/pdf"},
    ".png": {"image/png"},
    ".jpg": {"image/jpeg", "image/jpg"},
    ".jpeg": {"image/jpeg", "image/jpg"},
}
GEMINI_MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


class AppointmentOcrService:
    """Service for dual-document Appointment OCR extraction and staff review."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.patient_repo = PatientRepository(db)
        self.doctor_repo = DoctorRepository(db)
        self.department_repo = DepartmentRepository(db)
        self.audit_repo = AuditRepository(db)

    def _validate_signature(self, file_ext: str, file_bytes: bytes) -> None:
        if file_ext == ".pdf":
            if not file_bytes.lstrip().startswith(b"%PDF-"):
                raise BadRequestException("Invalid PDF file signature")
        elif file_ext == ".png":
            if not file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                raise BadRequestException("Invalid PNG file signature")
        elif file_ext in {".jpg", ".jpeg"}:
            if not file_bytes.startswith(b"\xff\xd8\xff"):
                raise BadRequestException("Invalid JPEG file signature")

    async def _validate_and_read_file(self, upload_file: UploadFile, label: str) -> dict[str, Any]:
        filename = (upload_file.filename or "").strip()
        file_ext = os.path.splitext(filename)[1].lower()
        if file_ext not in ALLOWED_EXTENSIONS:
            raise BadRequestException(
                f"Invalid file type for {label}. Supported types: PDF, PNG, JPG, JPEG"
            )

        content_type = (upload_file.content_type or "").lower().strip()
        if content_type not in ALLOWED_MIME_BY_EXT[file_ext]:
            raise BadRequestException(
                f"MIME type mismatch for {label}: '{content_type or 'unknown'}' does not match '{file_ext}'"
            )

        file_bytes = await upload_file.read()
        if not file_bytes:
            raise BadRequestException(f"Uploaded {label} file is empty")

        max_size_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
        if len(file_bytes) > max_size_bytes:
            raise BadRequestException(
                f"{label} file size exceeds limit of {settings.MAX_UPLOAD_SIZE_MB}MB"
            )

        self._validate_signature(file_ext, file_bytes)
        return {
            "filename": filename or f"{label}{file_ext}",
            "ext": file_ext,
            "mime_type": GEMINI_MIME_BY_EXT[file_ext],
            "file_size": len(file_bytes),
            "bytes": file_bytes,
        }

    async def _run_ocr(self, file_ext: str, file_bytes: bytes, label: str) -> str:
        try:
            if file_ext == ".pdf":
                raw_text = await asyncio.to_thread(extract_text_from_pdf_bytes, file_bytes)
            else:
                raw_text = await asyncio.to_thread(extract_text_from_image_bytes, file_bytes)
        except Exception as exc:
            logger.warning("OCR failed for %s: %s", label, type(exc).__name__)
            raise BadRequestException(f"Failed to read text from {label}") from exc

        if not raw_text or not raw_text.strip():
            raise BadRequestException(f"No readable text found in {label}")
        return raw_text

    async def _store_private_file(
        self, hospital_id: int, file_ext: str, mime_type: str, file_bytes: bytes
    ) -> tuple[str, str | None]:
        """Stores uploaded file privately; returns (storage_path, local_disk_path_for_cleanup)."""
        object_name = f"appointment_ocr/{hospital_id}/{uuid4()}{file_ext}"
        s3_url = await asyncio.to_thread(
            upload_file_to_s3, BytesIO(file_bytes), object_name, mime_type
        )
        if s3_url:
            return object_name, None

        local_dir = os.path.join(settings.UPLOAD_DIR, "appointment_ocr", str(hospital_id))
        os.makedirs(local_dir, exist_ok=True)
        local_name = os.path.basename(object_name)
        disk_path = os.path.join(local_dir, local_name)
        async with aiofiles.open(disk_path, "wb") as f:
            await f.write(file_bytes)
        return object_name, disk_path

    def _cleanup_local_files(self, disk_paths: list[str | None]) -> None:
        for path in disk_paths:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    logger.warning("Failed to clean up temporary OCR file")

    async def _extract_with_gemini(
        self,
        *,
        file_bytes: bytes,
        mime_type: str,
        raw_text: str,
        document_type: AppointmentOcrDocumentType,
    ) -> dict[str, Any]:
        api_key = (settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise BadRequestException("GEMINI_API_KEY environment variable is not set.")

        from google import genai
        from google.genai import types

        if document_type == AppointmentOcrDocumentType.PRESCRIPTION:
            response_schema = ExtractedPrescriptionFields
            system_prompt = (
                "You are an expert clinical document extractor analyzing a Doctor Prescription.\n"
                "Extract only facts explicitly present in the document into the JSON schema.\n"
                "RULES:\n"
                "1. Never invent or guess values or database IDs. If missing or unclear, return null.\n"
                "2. Do NOT treat prescription_date as recommended_date unless the document explicitly states an appointment/follow-up date.\n"
                "3. Keep patient details, prescribing doctor, department, symptoms, diagnosis, medicines, and notes accurate."
            )
        else:
            response_schema = ExtractedReferralFields
            system_prompt = (
                "You are an expert clinical document extractor analyzing a Doctor Referral Letter.\n"
                "Extract only facts explicitly present in the document into the JSON schema.\n"
                "RULES:\n"
                "1. Never invent or guess values or database IDs. If missing or unclear, return null.\n"
                "2. Keep referring_doctor_name and referred_doctor_name strictly distinct; do NOT assume the referring doctor is the appointment doctor.\n"
                "3. Do NOT treat referral_date as recommended_date unless an appointment date is explicitly stated."
            )

        client = genai.Client(api_key=api_key)
        primary_model = settings.GEMINI_MODEL or "gemini-2.5-flash"
        models_to_try = [primary_model]
        for fallback in ("gemini-2.5-flash", "gemini-1.5-flash", "gemini-2.0-flash"):
            if fallback not in models_to_try:
                models_to_try.append(fallback)

        contents = [
            types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
            "Analyze the attached document and raw OCR text to extract structured JSON. Return null for any missing field.",
            raw_text,
        ]

        def _call_model(candidate_model: str):
            return client.models.generate_content(
                model=candidate_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    temperature=0.0,
                    response_mime_type="application/json",
                    response_schema=response_schema,
                ),
            )

        response = None
        last_error: Exception | None = None
        for candidate_model in models_to_try:
            try:
                response = await asyncio.to_thread(_call_model, candidate_model)
                break
            except Exception as exc:
                last_error = exc
                logger.warning("Gemini model %s failed during appointment OCR", candidate_model)
                continue

        if response is None:
            raise BadRequestException("AI extraction failed for uploaded document") from last_error

        try:
            parsed_json = json.loads(response.text)
            validated = response_schema.model_validate(parsed_json)
            return validated.model_dump()
        except Exception as exc:
            raise BadRequestException("AI extraction returned invalid structured data") from exc

    @staticmethod
    def _norm(value: Any) -> str | None:
        if value is None:
            return None
        s = str(value).strip()
        return s.lower() if s else None

    def _detect_conflicts_and_combine(
        self, presc: dict[str, Any], referral: dict[str, Any]
    ) -> tuple[dict[str, Any], list[AppointmentOcrConflict], list[str]]:
        conflicts: list[AppointmentOcrConflict] = []
        warnings: list[str] = []

        comparisons = [
            (
                "patient_name",
                presc.get("patient_name"),
                referral.get("patient_name"),
                "Prescription and referral letter specify different patient names",
            ),
            (
                "patient_code",
                presc.get("patient_code"),
                referral.get("patient_code"),
                "Prescription and referral letter specify different patient codes",
            ),
            (
                "patient_mobile_number",
                presc.get("patient_mobile_number"),
                referral.get("patient_mobile_number"),
                "Prescription and referral letter specify different patient mobile numbers",
            ),
            (
                "doctor_name",
                presc.get("doctor_name"),
                referral.get("referred_doctor_name"),
                "Prescription and referral letter specify different doctors",
            ),
            (
                "department_name",
                presc.get("department_name"),
                referral.get("referred_department_name"),
                "Prescription and referral letter specify different departments",
            ),
            (
                "recommended_date",
                presc.get("recommended_date"),
                referral.get("recommended_date"),
                "Prescription and referral letter specify different recommended appointment dates",
            ),
            (
                "recommended_time",
                presc.get("recommended_time"),
                referral.get("recommended_time"),
                "Prescription and referral letter specify different recommended appointment times",
            ),
        ]

        conflicted_fields: set[str] = set()
        resolved: dict[str, Any] = {}
        for field, p_val, r_val, reason in comparisons:
            p_norm = self._norm(p_val)
            r_norm = self._norm(r_val)
            if p_norm and r_norm and p_norm != r_norm:
                conflicted_fields.add(field)
                conflicts.append(
                    AppointmentOcrConflict(
                        field=field,
                        prescription_value=p_val,
                        referral_value=r_val,
                        reason=reason,
                    )
                )
                warnings.append(f"Conflict detected on '{field}'; manual review required.")
                resolved[field] = None
            else:
                resolved[field] = p_val if p_norm else r_val

        def _merge_text(a: str | None, b: str | None) -> str | None:
            parts = [p.strip() for p in (a, b) if p and str(p).strip()]
            if not parts:
                return None
            if len(parts) == 2 and parts[0].lower() == parts[1].lower():
                return parts[0]
            return "; ".join(parts)

        combined_draft = {
            "patient_name": resolved.get("patient_name"),
            "patient_code": resolved.get("patient_code"),
            "patient_mobile_number": resolved.get("patient_mobile_number"),
            "doctor_name": resolved.get("doctor_name"),
            "department_name": resolved.get("department_name"),
            "appointment_date": resolved.get("recommended_date"),
            "appointment_time": resolved.get("recommended_time"),
            "appointment_type": presc.get("appointment_type") or referral.get("appointment_type"),
            "consultation_type": presc.get("consultation_type") or referral.get("consultation_type"),
            "symptoms": _merge_text(presc.get("symptoms"), referral.get("symptoms")),
            "notes": _merge_text(presc.get("notes"), referral.get("notes")),
            "referral_reason": referral.get("referral_reason"),
            "referred_to": referral.get("referred_to"),
        }
        return combined_draft, conflicts, warnings

    async def _match_entities(
        self, combined_draft: dict[str, Any], hospital_id: int
    ) -> tuple[AppointmentOcrMatchedEntities, list[str]]:
        warnings: list[str] = []

        # 1. Patient matching (strictly hospital-scoped)
        patient_matches: dict[int, AppointmentOcrCandidate] = {}
        p_code = (combined_draft.get("patient_code") or "").strip()
        p_phone = (combined_draft.get("patient_mobile_number") or "").strip()
        p_name = (combined_draft.get("patient_name") or "").strip()

        if p_code:
            if p_code.isdigit():
                by_id = await self.patient_repo.get_by_id(int(p_code), hospital_id=hospital_id)
                if by_id:
                    patient_matches[by_id.id] = AppointmentOcrCandidate(
                        id=by_id.id,
                        name=f"{by_id.first_name} {by_id.last_name}".strip(),
                        secondary=by_id.patient_code,
                    )
            for p in await self.patient_repo.search(p_code, skip=0, limit=5, hospital_id=hospital_id):
                patient_matches[p.id] = AppointmentOcrCandidate(
                    id=p.id,
                    name=f"{p.first_name} {p.last_name}".strip(),
                    secondary=p.patient_code,
                )
        if p_phone and not patient_matches:
            by_phone = await self.patient_repo.get_by_phone(p_phone, hospital_id=hospital_id)
            if by_phone:
                patient_matches[by_phone.id] = AppointmentOcrCandidate(
                    id=by_phone.id,
                    name=f"{by_phone.first_name} {by_phone.last_name}".strip(),
                    secondary=by_phone.patient_code,
                )
        if p_name and not patient_matches:
            for p in await self.patient_repo.search(p_name, skip=0, limit=5, hospital_id=hospital_id):
                patient_matches[p.id] = AppointmentOcrCandidate(
                    id=p.id,
                    name=f"{p.first_name} {p.last_name}".strip(),
                    secondary=p.patient_code,
                )

        patient_candidates = list(patient_matches.values())
        patient_id = patient_candidates[0].id if len(patient_candidates) == 1 else None
        if len(patient_candidates) > 1:
            warnings.append("Multiple matching patients found; staff selection required.")

        # 2. Doctor matching (strictly hospital-scoped)
        doctor_candidates: list[AppointmentOcrCandidate] = []
        d_name = (combined_draft.get("doctor_name") or "").strip()
        if d_name:
            clean_doc = d_name.replace("Dr.", "").replace("Dr", "").strip() or d_name
            docs = await self.doctor_repo.search(clean_doc, skip=0, limit=5, hospital_id=hospital_id)
            doctor_candidates = [
                AppointmentOcrCandidate(
                    id=d.id,
                    name=f"{d.first_name} {d.last_name}".strip(),
                    secondary=getattr(d, "specialization", None),
                )
                for d in docs
            ]
        doctor_id = doctor_candidates[0].id if len(doctor_candidates) == 1 else None
        if len(doctor_candidates) > 1:
            warnings.append("Multiple matching doctors found; staff selection required.")

        # 3. Department matching (strictly hospital-scoped)
        department_candidates: list[AppointmentOcrCandidate] = []
        dept_name = (combined_draft.get("department_name") or "").strip()
        if dept_name:
            dept = await self.department_repo.get_by_name(dept_name, hospital_id=hospital_id)
            if not dept:
                dept = await self.department_repo.get_by_code(dept_name, hospital_id=hospital_id)
            if dept:
                department_candidates = [
                    AppointmentOcrCandidate(
                        id=dept.department_id,
                        name=dept.name,
                        secondary=dept.code,
                    )
                ]
        department_id = department_candidates[0].id if len(department_candidates) == 1 else None

        return (
            AppointmentOcrMatchedEntities(
                patient_id=patient_id,
                patient_candidates=patient_candidates,
                doctor_id=doctor_id,
                doctor_candidates=doctor_candidates,
                department_id=department_id,
                department_candidates=department_candidates,
            ),
            warnings,
        )

    @staticmethod
    def _compute_missing_required(
        patient_id: int | None, doctor_id: int | None, combined_draft: dict[str, Any]
    ) -> list[str]:
        missing: list[str] = []
        if not patient_id:
            missing.append("patient_id")
        if not doctor_id:
            missing.append("doctor_id")
        if not combined_draft.get("appointment_date"):
            missing.append("appointment_date")
        if not combined_draft.get("appointment_time"):
            missing.append("appointment_time")
        return missing

    async def _generate_letterhead_pdf_meta(
        self,
        prescription_id: int,
        hospital_id: int,
        doctor_id: int | None = None,
        current_user=None,
    ) -> dict[str, Any]:
        from app.services.letterhead_service import LetterheadService

        pdf_response = await LetterheadService(self.db).generate_letterhead_pdf(
            prescription_id=prescription_id,
            hospital_id=hospital_id,
            doctor_id=doctor_id,
            current_user=current_user,
        )
        pdf_bytes = bytes(pdf_response.body or b"")
        if not pdf_bytes:
            raise BadRequestException("Generated Hospital Letterhead PDF is empty")

        max_size_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
        if len(pdf_bytes) > max_size_bytes:
            raise BadRequestException(
                f"Generated Hospital Letterhead PDF exceeds limit of {settings.MAX_UPLOAD_SIZE_MB}MB"
            )

        self._validate_signature(".pdf", pdf_bytes)

        filename = f"hospital_letterhead_{prescription_id}.pdf"
        content_disp = pdf_response.headers.get("Content-Disposition", "")
        if 'filename="' in content_disp:
            parsed_name = content_disp.split('filename="', 1)[1].split('"', 1)[0].strip()
            if parsed_name:
                filename = parsed_name

        return {
            "filename": filename,
            "ext": ".pdf",
            "mime_type": "application/pdf",
            "file_size": len(pdf_bytes),
            "bytes": pdf_bytes,
        }

    async def extract_and_store(
        self,
        user_id: int,
        hospital_id: int,
        prescription_id: int | None = None,
        letterhead_file: UploadFile | None = None,
        doctor_id: int | None = None,
        current_user=None,
    ) -> AppointmentOcrExtractResponse:
        if prescription_id is None and letterhead_file is None:
            raise BadRequestException("Either prescription_id or letterhead_file must be provided")

        if prescription_id is not None:
            presc_meta = await self._generate_letterhead_pdf_meta(
                prescription_id=prescription_id,
                hospital_id=hospital_id,
                doctor_id=doctor_id,
                current_user=current_user,
            )
        else:
            presc_meta = await self._validate_and_read_file(letterhead_file, "letterhead_file")

        temp_disk_paths: list[str | None] = []
        try:
            presc_text = await self._run_ocr(presc_meta["ext"], presc_meta["bytes"], "letterhead_file")
            presc_data = await self._extract_with_gemini(
                file_bytes=presc_meta["bytes"],
                mime_type=presc_meta["mime_type"],
                raw_text=presc_text,
                document_type=AppointmentOcrDocumentType.PRESCRIPTION,
            )

            presc_storage, presc_disk = await self._store_private_file(
                hospital_id, presc_meta["ext"], presc_meta["mime_type"], presc_meta["bytes"]
            )
            temp_disk_paths.append(presc_disk)

            combined_draft, conflicts, warnings = self._detect_conflicts_and_combine(presc_data, {})
            matched_entities, match_warnings = await self._match_entities(combined_draft, hospital_id)
            warnings.extend(match_warnings)
            missing_required = self._compute_missing_required(
                matched_entities.patient_id, matched_entities.doctor_id, combined_draft
            )

            extraction = AppointmentOcrExtraction(
                hospital_id=hospital_id,
                patient_id=matched_entities.patient_id,
                doctor_id=matched_entities.doctor_id,
                department_id=matched_entities.department_id,
                combined_draft=combined_draft,
                conflicts=[c.model_dump() for c in conflicts],
                missing_required_fields=missing_required,
                status=AppointmentOcrStatus.PENDING.value,
                created_by=user_id,
            )
            self.db.add(extraction)
            await self.db.flush()

            presc_doc = AppointmentOcrDocument(
                extraction_id=extraction.id,
                hospital_id=hospital_id,
                document_type=AppointmentOcrDocumentType.PRESCRIPTION.value,
                original_filename=presc_meta["filename"],
                mime_type=presc_meta["mime_type"],
                file_size=presc_meta["file_size"],
                storage_path=presc_storage,
                extracted_text=presc_text,
                extracted_data=presc_data,
                extraction_status=AppointmentOcrStatus.PENDING.value,
            )
            self.db.add(presc_doc)
            await self.db.flush()

            await self.audit_repo.create(
                action="create",
                resource="appointment_ocr_extraction",
                user_id=user_id,
                resource_id=str(extraction.id),
                hospital_id=hospital_id,
                details="Appointment OCR extracted (status=PENDING)",
            )

            return AppointmentOcrExtractResponse(
                extraction_id=extraction.id,
                hospital_id=hospital_id,
                appointment_id=extraction.appointment_id,
                status=extraction.status,
                prescription_extracted=presc_data,
                referral_extracted={},
                combined_draft=combined_draft,
                matched_entities=matched_entities,
                conflicts=conflicts,
                missing_required_fields=missing_required,
                warnings=warnings,
                documents=[AppointmentOcrDocumentSummary.model_validate(presc_doc)],
                created_at=extraction.created_at,
                updated_at=extraction.updated_at,
            )
        except Exception:
            self._cleanup_local_files(temp_disk_paths)
            raise

    async def get_extraction(
        self, extraction_id: int, hospital_id: int
    ) -> AppointmentOcrExtractResponse:
        res = await self.db.execute(
            select(AppointmentOcrExtraction)
            .where(
                AppointmentOcrExtraction.id == extraction_id,
                AppointmentOcrExtraction.hospital_id == hospital_id,
            )
            .options(selectinload(AppointmentOcrExtraction.documents))
        )
        extraction = res.scalar_one_or_none()
        if not extraction:
            raise NotFoundException("Appointment OCR extraction not found")

        presc_data: dict[str, Any] = {}
        ref_data: dict[str, Any] = {}
        for doc in extraction.documents:
            if doc.document_type == AppointmentOcrDocumentType.PRESCRIPTION.value:
                presc_data = doc.extracted_data or {}
            elif doc.document_type == AppointmentOcrDocumentType.REFERRAL.value:
                ref_data = doc.extracted_data or {}

        conflicts = [AppointmentOcrConflict(**c) for c in (extraction.conflicts or [])]
        return AppointmentOcrExtractResponse(
            extraction_id=extraction.id,
            hospital_id=extraction.hospital_id,
            appointment_id=extraction.appointment_id,
            status=extraction.status,
            prescription_extracted=presc_data,
            referral_extracted=ref_data,
            combined_draft=extraction.combined_draft or {},
            matched_entities=AppointmentOcrMatchedEntities(
                patient_id=extraction.patient_id,
                doctor_id=extraction.doctor_id,
                department_id=extraction.department_id,
            ),
            conflicts=conflicts,
            missing_required_fields=extraction.missing_required_fields or [],
            warnings=[],
            documents=[AppointmentOcrDocumentSummary.model_validate(d) for d in extraction.documents],
            created_at=extraction.created_at,
            updated_at=extraction.updated_at,
        )

    async def review_extraction(
        self,
        extraction_id: int,
        data: AppointmentOcrReviewRequest,
        user_id: int,
        hospital_id: int,
    ) -> AppointmentOcrExtractResponse:
        res = await self.db.execute(
            select(AppointmentOcrExtraction)
            .where(
                AppointmentOcrExtraction.id == extraction_id,
                AppointmentOcrExtraction.hospital_id == hospital_id,
            )
            .options(selectinload(AppointmentOcrExtraction.documents))
        )
        extraction = res.scalar_one_or_none()
        if not extraction:
            raise NotFoundException("Appointment OCR extraction not found")

        if extraction.status == AppointmentOcrStatus.CONFIRMED.value:
            raise BadRequestException("Confirmed OCR extraction cannot be modified")
        if extraction.status == AppointmentOcrStatus.FAILED.value:
            raise BadRequestException("Failed OCR extraction cannot be reviewed")

        if data.patient_id is not None:
            patient = await self.patient_repo.get_by_id(data.patient_id, hospital_id=hospital_id)
            if not patient:
                raise NotFoundException("Patient not found in this hospital")
            extraction.patient_id = patient.id

        if data.doctor_id is not None:
            doctor = await self.doctor_repo.get_by_id(data.doctor_id, hospital_id=hospital_id)
            if not doctor:
                raise NotFoundException("Doctor not found in this hospital")
            extraction.doctor_id = doctor.id

        if data.department_id is not None:
            dept = await self.department_repo.get_by_id(data.department_id, hospital_id=hospital_id)
            if not dept:
                raise NotFoundException("Department not found in this hospital")
            extraction.department_id = dept.department_id

        draft = dict(extraction.combined_draft or {})
        updates = data.model_dump(exclude_unset=True, exclude={"patient_id", "doctor_id", "department_id"})
        for key, value in updates.items():
            if hasattr(value, "isoformat"):
                draft[key] = value.isoformat()
            else:
                draft[key] = value

        extraction.combined_draft = draft
        extraction.missing_required_fields = self._compute_missing_required(
            extraction.patient_id, extraction.doctor_id, draft
        )
        extraction.status = AppointmentOcrStatus.REVIEWED.value
        await self.db.flush()

        await self.audit_repo.create(
            action="review",
            resource="appointment_ocr_extraction",
            user_id=user_id,
            resource_id=str(extraction.id),
            hospital_id=hospital_id,
            details="Staff reviewed Appointment OCR extraction (status=REVIEWED)",
        )
        return await self.get_extraction(extraction.id, hospital_id=hospital_id)
