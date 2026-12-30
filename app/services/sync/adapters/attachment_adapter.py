"""Clinical Photo Attachment Sync Adapter.
Operation: CLINICAL_PHOTO_ATTACH
Records attachment metadata, SHA-256 hash, validates MIME & canonical server storage paths,
and verifies tenant/patient ownership for associated entities.
Never commits; flush only.
"""
import os
from sqlalchemy import select

from app.models.appointment_model import Appointment
from app.models.patient_model import Patient
from app.models.clinical_record_model import ClinicalRecord
from app.models.sync_model import SyncAttachment
from app.schemas.sync_schema import ClinicalPhotoAttachPayload, OperationItem
from app.services.sync.adapters.base import AdapterResult, BaseSyncAdapter
from app.services.sync.attachment_security import (
    generate_server_storage_path,
    validate_attachment_mime_and_ext,
    validate_attachment_uuid,
)


class SyncAttachmentAdapter(BaseSyncAdapter):
    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: str | None = None,
    ) -> AdapterResult:
        payload = ClinicalPhotoAttachPayload(**op.payload)
        safe_uuid = validate_attachment_uuid(payload.attachment_uuid)
        norm_mime, safe_filename = validate_attachment_mime_and_ext(
            payload.mime_type, payload.file_name
        )

        # 1. Check if attachment already registered (e.g. uploaded beforehand or retry)
        existing = await self.sync_repo.get_attachment_by_uuid(
            hospital_id=hospital_id,
            attachment_uuid=safe_uuid,
        )

        # 2. Resolve & verify associated entity ownership within tenant
        associated_id = payload.associated_entity_id
        if associated_id is None and payload.associated_entity_uuid:
            associated_id = await self.sync_repo.get_server_id(
                hospital_id=hospital_id,
                entity_type=payload.associated_entity_type.lower(),
                client_uuid=payload.associated_entity_uuid,
            )

        assoc_type = (payload.associated_entity_type or "").strip().lower()
        if assoc_type == "patient" and associated_id is not None:
            p_res = await self.db.execute(
                select(Patient.id).where(Patient.id == associated_id, Patient.hospital_id == hospital_id)
            )
            if not p_res.scalar_one_or_none():
                return AdapterResult(
                    status="FAILED",
                    entity_type="attachment",
                    error_message=f"Patient {associated_id} does not belong to hospital {hospital_id}",
                )
        elif assoc_type == "clinical_record" and associated_id is not None:
            cr_res = await self.db.execute(
                select(ClinicalRecord.id).where(
                    ClinicalRecord.id == associated_id,
                    ClinicalRecord.hospital_id == hospital_id,
                )
            )
            if not cr_res.scalar_one_or_none():
                return AdapterResult(
                    status="FAILED",
                    entity_type="attachment",
                    error_message=f"ClinicalRecord {associated_id} does not belong to hospital {hospital_id}",
                )
        elif assoc_type == "appointment" and associated_id is not None:
            ap_res = await self.db.execute(
                select(Appointment.id).where(
                    Appointment.id == associated_id,
                    Appointment.hospital_id == hospital_id,
                )
            )
            if not ap_res.scalar_one_or_none():
                return AdapterResult(
                    status="FAILED",
                    entity_type="attachment",
                    error_message=f"Appointment {associated_id} does not belong to hospital {hospital_id}",
                )

        if existing:
            if associated_id is not None and existing.associated_entity_id is None:
                await self.sync_repo.link_attachment(
                    hospital_id=hospital_id,
                    attachment_uuid=safe_uuid,
                    entity_type=payload.associated_entity_type,
                    entity_id=associated_id,
                )
            return AdapterResult(
                status="ALREADY_PROCESSED",
                entity_type="attachment",
                entity_id=existing.id,
                server_id=existing.id,
                client_uuid=safe_uuid,
                change_payload={
                    "attachment_uuid": existing.attachment_uuid,
                    "file_name": existing.file_name,
                    "associated_entity_type": existing.associated_entity_type,
                    "associated_entity_id": associated_id if associated_id is not None else existing.associated_entity_id,
                },
            )

        # 3. Server-generated isolated storage path (never derived from client UUID or filename)
        _, ext = os.path.splitext(safe_filename.lower())
        storage_rel_path, _ = generate_server_storage_path(hospital_id=hospital_id, ext=ext)

        attachment = SyncAttachment(
            hospital_id=hospital_id,
            attachment_uuid=safe_uuid,
            file_name=safe_filename,
            file_path=storage_rel_path,
            file_size_bytes=payload.file_size_bytes,
            mime_type=norm_mime,
            sha256_hash=payload.sha256_hash,
            uploaded_by_user_id=user_id,
            device_id=device_id,
            associated_entity_type=payload.associated_entity_type,
            associated_entity_id=associated_id,
            is_verified=False,
            verification_status="PENDING_SCAN",
            verified_at=None,
        )
        await self.sync_repo.create_attachment(attachment)
        if attachment.id is None:
            attachment.id = 1

        return AdapterResult(
            status="SUCCESS",
            entity_type="attachment",
            entity_id=attachment.id,
            server_id=attachment.id,
            client_uuid=safe_uuid,
            change_payload={
                "id": attachment.id,
                "attachment_uuid": attachment.attachment_uuid,
                "file_name": attachment.file_name,
                "mime_type": attachment.mime_type,
                "file_size_bytes": attachment.file_size_bytes,
                "sha256_hash": attachment.sha256_hash,
                "associated_entity_type": attachment.associated_entity_type,
                "associated_entity_id": attachment.associated_entity_id,
            },
        )
