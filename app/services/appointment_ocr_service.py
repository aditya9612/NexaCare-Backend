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
from app.repositories.pharmacy_repository import PrescriptionRepository
from app.schemas.appointment_ocr_schema import (
    AppointmentOcrCandidate,
    AppointmentOcrConflict,
    AppointmentOcrDocumentSummary,
    AppointmentOcrExtractResponse,
    AppointmentOcrMatchedEntities,
    AppointmentOcrReviewRequest,
    ExtractedDocumentFields,
    PatientPrescriptionListResponse,
    PatientPrescriptionSummary,
)
from app.utils.appointment_document_extractor import (
    extract_document_text_sync,
    validate_file_signature,
    validate_upload_metadata,
)
from app.utils.ocr import extract_text_from_image_bytes, extract_text_from_pdf_bytes  # noqa: F401
from app.utils.s3 import upload_file_to_s3

logger = logging.getLogger("nexacare.appointment.ocr")


class AppointmentOcrService:
    """Service for multi-format Appointment OCR extraction, prescription auto-fetch, and review."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.patient_repo = PatientRepository(db)
        self.doctor_repo = DoctorRepository(db)
        self.department_repo = DepartmentRepository(db)
        self.prescription_repo = PrescriptionRepository(db)
        self.audit_repo = AuditRepository(db)

    async def list_patient_prescriptions(
        self,
        patient_id: int,
        hospital_id: int,
        page: int = 1,
        size: int = 20,
    ) -> PatientPrescriptionListResponse:
        patient = await self.patient_repo.get_by_id(patient_id, hospital_id=hospital_id)
        if not patient:
            raise NotFoundException("Patient not found in this hospital")

        skip = (page - 1) * size
        prescriptions = await self.prescription_repo.list_all(
            skip=skip,
            limit=size,
            patient_id=patient_id,
            hospital_id=hospital_id,
        )
        total = await self.prescription_repo.count_all(
            patient_id=patient_id,
            hospital_id=hospital_id,
        )

        patient_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip() or f"Patient #{patient.id}"
        doctor_cache: dict[int, str | None] = {}
        items: list[PatientPrescriptionSummary] = []

        for rx in prescriptions:
            doc_name: str | None = None
            if rx.doctor_id:
                if rx.doctor_id not in doctor_cache:
                    doc = await self.doctor_repo.get_by_id(rx.doctor_id, hospital_id=hospital_id)
                    if doc:
                        full = f"{doc.first_name or ''} {doc.last_name or ''}".strip()
                        doctor_cache[rx.doctor_id] = full if full.lower().startswith("dr.") else f"Dr. {full}".strip()
                    else:
                        doctor_cache[rx.doctor_id] = None
                doc_name = doctor_cache[rx.doctor_id]

            items.append(
                PatientPrescriptionSummary(
                    prescription_id=rx.id,
                    prescription_number=rx.prescription_number,
                    prescription_date=rx.created_at,
                    doctor_id=rx.doctor_id,
                    doctor_name=doc_name,
                    patient_id=patient.id,
                    patient_name=patient_name,
                    status=getattr(rx, "status", None),
                )
            )

        return PatientPrescriptionListResponse(
            patient_id=patient_id,
            total=total,
            page=page,
            size=size,
            items=items,
        )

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
        raw_text: str,
        binary_bytes: bytes | None = None,
        gemini_mime_type: str | None = None,
        supports_multimodal: bool = False,
    ) -> dict[str, Any]:
        api_key = (settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise BadRequestException("GEMINI_API_KEY environment variable is not set.")

        from google import genai
        from google.genai import types

        system_prompt = (
            "You are an expert clinical and hospital intake document extractor.\n"
            "Analyze the provided document (prescription, referral letter, discharge summary, lab report, "
            "medical record, ID card, or general office document) and extract only information explicitly present.\n"
            "RULES:\n"
            "1. Never invent or guess values or database IDs (never fabricate patient_id, doctor_id, department_id, dates, or times).\n"
            "2. If a field is missing or unclear, return null.\n"
            "3. Do NOT treat prescription_date, document issue date, or date of birth as appointment_date. "
            "Only populate appointment_date/appointment_time if a consultation/follow-up/appointment date or time is explicitly stated.\n"
            "4. Set document_category accurately and set is_appointment_relevant=false for non-appointment documents such as ID cards."
        )

        client = genai.Client(api_key=api_key)
        primary_model = settings.GEMINI_MODEL or "gemini-3.5-flash-lite"
        models_to_try = [primary_model]
        for fallback in ("gemini-3.5-flash-lite", "gemini-3.8-flash"):
            if fallback not in models_to_try:
                models_to_try.append(fallback)

        contents: list[Any] = []
        if supports_multimodal and binary_bytes and gemini_mime_type:
            contents.append(types.Part.from_bytes(data=binary_bytes, mime_type=gemini_mime_type))
        contents.append(
            "Extract structured appointment-relevant JSON from the provided document content. Return null for any missing field."
        )
        contents.append(raw_text)

        def _call_model(candidate_model: str):
            return client.models.generate_content(
                model=candidate_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    temperature=0.0,
                    response_mime_type="application/json",
                    response_schema=ExtractedDocumentFields,
                ),
            )

        response = None
        primary_error: Exception | None = None
        for candidate_model in models_to_try:
            try:
                response = await asyncio.to_thread(_call_model, candidate_model)
                break
            except Exception as exc:
                if primary_error is None:
                    primary_error = exc
                logger.warning(
                    "Gemini model %s failed during appointment OCR: %s",
                    candidate_model,
                    exc,
                )
                continue

        if response is None:
            raise BadRequestException("AI extraction failed for uploaded document") from primary_error

        try:
            parsed_json = json.loads(response.text)
            validated = ExtractedDocumentFields.model_validate(parsed_json)
            return validated.model_dump()
        except Exception as exc:
            raise BadRequestException("AI extraction returned invalid structured data") from exc

    async def _match_entities(
        self, combined_draft: dict[str, Any], hospital_id: int
    ) -> tuple[AppointmentOcrMatchedEntities, list[str]]:
        warnings: list[str] = []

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
                        secondary=getattr(dept, "department_code", None),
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
        patient_id: int | None = None,
        doctor_id: int | None = None,
        current_user=None,
    ) -> dict[str, Any]:
        if patient_id is not None:
            rx = await self.prescription_repo.get_by_id(prescription_id, hospital_id=hospital_id)
            if not rx:
                raise NotFoundException("Prescription not found")
            if rx.patient_id != patient_id:
                raise BadRequestException("Selected prescription does not belong to the specified patient")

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

        validate_file_signature(".pdf", pdf_bytes)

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
            "gemini_mime_type": "application/pdf",
            "file_size": len(pdf_bytes),
            "bytes": pdf_bytes,
        }

    async def extract_and_store(
        self,
        user_id: int,
        hospital_id: int,
        prescription_id: int | None = None,
        patient_id: int | None = None,
        document_file: UploadFile | None = None,
        doctor_id: int | None = None,
        current_user=None,
    ) -> AppointmentOcrExtractResponse:
        provided_sources = sum(
            1 for src in (prescription_id, document_file) if src is not None
        )
        if provided_sources == 0:
            raise BadRequestException(
                "Either prescription_id or document_file must be provided"
            )
        if provided_sources > 1:
            raise BadRequestException(
                "Provide only one document source: either prescription_id or document_file"
            )

        if prescription_id is not None:
            doc_meta = await self._generate_letterhead_pdf_meta(
                prescription_id=prescription_id,
                hospital_id=hospital_id,
                patient_id=patient_id,
                doctor_id=doctor_id,
                current_user=current_user,
            )
            stored_doc_type = AppointmentOcrDocumentType.PRESCRIPTION.value
        else:
            raw_bytes = await document_file.read()
            doc_meta = validate_upload_metadata(
                document_file.filename or "",
                document_file.content_type,
                raw_bytes,
                "document_file",
            )
            stored_doc_type = "GENERAL_DOCUMENT"

        temp_disk_paths: list[str | None] = []
        try:
            extracted_text, gemini_binary, supports_multimodal = await asyncio.to_thread(
                extract_document_text_sync, doc_meta["ext"], doc_meta["bytes"]
            )
            if not extracted_text:
                raise BadRequestException("No readable text found in uploaded document")

            extracted_data = await self._extract_with_gemini(
                raw_text=extracted_text,
                binary_bytes=gemini_binary,
                gemini_mime_type=doc_meta["gemini_mime_type"],
                supports_multimodal=supports_multimodal,
            )

            storage_path, disk_path = await self._store_private_file(
                hospital_id, doc_meta["ext"], doc_meta["mime_type"], doc_meta["bytes"]
            )
            temp_disk_paths.append(disk_path)

            combined_draft = {
                "document_category": extracted_data.get("document_category"),
                "is_appointment_relevant": extracted_data.get("is_appointment_relevant", False),
                "patient_name": extracted_data.get("patient_name"),
                "patient_code": extracted_data.get("patient_code"),
                "patient_mobile_number": extracted_data.get("patient_mobile_number"),
                "doctor_name": extracted_data.get("doctor_name"),
                "department_name": extracted_data.get("department_name"),
                "appointment_date": extracted_data.get("appointment_date"),
                "appointment_time": extracted_data.get("appointment_time"),
                "appointment_type": extracted_data.get("appointment_type"),
                "consultation_type": extracted_data.get("consultation_type"),
                "symptoms": extracted_data.get("symptoms"),
                "diagnosis": extracted_data.get("diagnosis"),
                "notes": extracted_data.get("notes"),
            }

            warnings: list[str] = []
            if not extracted_data.get("is_appointment_relevant", False):
                warnings.append(
                    "Uploaded document does not appear to contain appointment scheduling details; please review and enter missing fields."
                )

            matched_entities, match_warnings = await self._match_entities(combined_draft, hospital_id)
            warnings.extend(match_warnings)

            if patient_id is not None and matched_entities.patient_id is None:
                selected_patient = await self.patient_repo.get_by_id(patient_id, hospital_id=hospital_id)
                if not selected_patient:
                    raise NotFoundException("Patient not found in this hospital")
                matched_entities.patient_id = selected_patient.id

            missing_required = self._compute_missing_required(
                matched_entities.patient_id, matched_entities.doctor_id, combined_draft
            )

            extraction = AppointmentOcrExtraction(
                hospital_id=hospital_id,
                patient_id=matched_entities.patient_id,
                doctor_id=matched_entities.doctor_id,
                department_id=matched_entities.department_id,
                combined_draft=combined_draft,
                conflicts=[],
                missing_required_fields=missing_required,
                status=AppointmentOcrStatus.PENDING.value,
                created_by=user_id,
            )
            self.db.add(extraction)
            await self.db.flush()

            doc_row = AppointmentOcrDocument(
                extraction_id=extraction.id,
                hospital_id=hospital_id,
                document_type=stored_doc_type,
                original_filename=doc_meta["filename"],
                mime_type=doc_meta["mime_type"],
                file_size=doc_meta["file_size"],
                storage_path=storage_path,
                extracted_text=extracted_text,
                extracted_data=extracted_data,
                extraction_status=AppointmentOcrStatus.PENDING.value,
            )
            self.db.add(doc_row)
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
                document_category=extracted_data.get("document_category"),
                is_appointment_relevant=bool(extracted_data.get("is_appointment_relevant", False)),
                prescription_extracted=extracted_data,
                referral_extracted={},
                combined_draft=combined_draft,
                matched_entities=matched_entities,
                conflicts=[],
                missing_required_fields=missing_required,
                warnings=warnings,
                documents=[AppointmentOcrDocumentSummary.model_validate(doc_row)],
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

        doc_data: dict[str, Any] = {}
        if extraction.documents:
            doc_data = extraction.documents[0].extracted_data or {}

        draft = extraction.combined_draft or {}
        conflicts = [AppointmentOcrConflict(**c) for c in (extraction.conflicts or [])]
        return AppointmentOcrExtractResponse(
            extraction_id=extraction.id,
            hospital_id=extraction.hospital_id,
            appointment_id=extraction.appointment_id,
            status=extraction.status,
            document_category=draft.get("document_category") or doc_data.get("document_category"),
            is_appointment_relevant=bool(
                draft.get("is_appointment_relevant", doc_data.get("is_appointment_relevant", True))
            ),
            prescription_extracted=doc_data,
            referral_extracted={},
            combined_draft=draft,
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
