from datetime import date
from fastapi import UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    BadRequestException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from app.models.patient_model import FamilyMember, Patient, PatientBulkUploadJob, PatientDocument
from app.repositories.audit_repository import AuditRepository
from app.repositories.patient_repository import PatientRepository
from app.schemas.patient_schema import (
    FamilyMemberCreate,
    FamilyMemberResponse,
    PatientCreate,
    PatientDocumentResponse,
    PatientResponse,
    PatientCreateResponse,
    PatientUpdate,
)
from app.utils.file_upload import save_upload_file
from app.utils.helpers import generate_mrn
from app.utils.pagination import build_paginated_result


class PatientService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = PatientRepository(db)
        self.audit_repo = AuditRepository(db)

    def _begin_savepoint(self):
        """Return an async savepoint context manager when backed by a real AsyncSession."""
        fn = getattr(self.db, "begin_nested", None)
        if callable(fn):
            ctx = fn()
            if hasattr(ctx, "__aenter__"):
                return ctx
            if hasattr(ctx, "close"):
                ctx.close()
        return None

    @staticmethod
    def _is_patient_code_duplicate_error(exc: IntegrityError) -> bool:
        err_text = str(exc.orig if exc.orig is not None else exc).lower()
        return "patient_code" in err_text or "ix_patients_patient_code" in err_text

    async def _enrich_assigned_patients(self, patient_responses: list[PatientResponse], patient_ids: list[int], current_user) -> None:
        """
        Enriches PatientResponse objects with bed allocation and clinical status details
        specifically for the logged-in nurse, performing batch queries to avoid N+1 issues.
        """
        if not patient_ids or not current_user or not current_user.role or current_user.role.name.lower() != "nurse":
            return

        # 1. Resolve nurse_id first
        from app.models.nurse_model import Nurse
        from sqlalchemy import select
        res = await self.db.execute(select(Nurse.id).where(Nurse.user_id == current_user.id))
        nurse_id = res.scalar_one_or_none()
        if not nurse_id:
            return

        # 2. Fetch Bed allocation details (Bed, Room, Floor)
        from app.models.bed_allocation_model import Bed, Room, Floor
        bed_query = (
            select(Bed, Room, Floor)
            .join(Room, Room.id == Bed.room_id)
            .join(Floor, Floor.id == Room.floor_id)
            .where(
                Bed.patient_id.in_(patient_ids),
                Bed.status.in_(["Occupied", "Reserved"])
            )
        )
        bed_results = await self.db.execute(bed_query)
        bed_lookup = {}
        for bed, room, floor in bed_results.all():
            from app.schemas.patient_schema import PatientBedAllocationResponse
            bed_lookup[bed.patient_id] = PatientBedAllocationResponse(
                bed_id=bed.id,
                bed_name=bed.name,
                bed_type=bed.type,
                room_id=room.id,
                room_number=room.number,
                room_name=room.name,
                floor_id=floor.id,
                floor_number=floor.number,
                floor_name=floor.name,
                allocation_time=bed.allocation_time,
                admission_date=bed.admission_date
            )

        # 3. Fetch NursePatientAssignment status
        from app.models.nurse_model import NursePatientAssignment
        assign_query = (
            select(NursePatientAssignment)
            .where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.patient_id.in_(patient_ids),
                NursePatientAssignment.status == "Active"
            )
        )
        assign_results = await self.db.execute(assign_query)
        status_lookup = {
            a.patient_id: a.patient_status 
            for a in assign_results.scalars().all()
        }

        # 4. Map back to responses
        for p_res in patient_responses:
            p_res.bed_allocation = bed_lookup.get(p_res.id)
            p_res.condition_status = status_lookup.get(p_res.id)

    async def _resolve_allowed_patient_ids(self, current_user) -> list[int] | None:
        if not current_user or not current_user.role:
            return None
        role_name = current_user.role.name.lower()
        if role_name != "patient":
            return None

        from app.utils.phone_utils import indian_mobile_last10
        from sqlalchemy import select, or_, func

        phones = set()
        emails = set()
        if current_user.phone:
            phones.add(current_user.phone.strip())
        if current_user.email:
            emails.add(current_user.email.strip().lower())

        # Find any Patient row directly linked to this user_id
        direct_patients_stmt = select(Patient).where(
            Patient.user_id == current_user.id,
            Patient.is_deleted.is_(False)
        )
        direct_patients = (await self.db.scalars(direct_patients_stmt)).all()
        direct_patient_ids = {p.id for p in direct_patients}
        for p in direct_patients:
            if p.phone:
                phones.add(p.phone.strip())
            if p.email:
                emails.add(p.email.strip().lower())

        conditions = [Patient.user_id == current_user.id]
        if direct_patient_ids:
            conditions.append(Patient.id.in_(list(direct_patient_ids)))
            conditions.append(Patient.guardian_patient_id.in_(list(direct_patient_ids)))

        for ph in phones:
            conditions.append(Patient.phone == ph)
            last10 = indian_mobile_last10(ph)
            if last10 and len(last10) == 10:
                conditions.append(Patient.phone.like(f"%{last10}%"))

        for em in emails:
            conditions.append(func.lower(Patient.email) == em)

        stmt = select(Patient.id).where(
            Patient.is_deleted.is_(False),
            or_(*conditions)
        )
        matched_ids = (await self.db.scalars(stmt)).all()
        return list(set(matched_ids))

    def _resolve_tenant_hospital_id(self, current_user, hospital_id: int | None = None) -> int | None:
        from app.core.dependencies import resolve_tenant_id
        if current_user is not None:
            return resolve_tenant_id(current_user, hospital_id)
        return hospital_id

    async def list_patients(
        self,
        page: int = 1,
        size: int = 20,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        start_date: date | None = None,
        end_date: date | None = None,
        doctor_id: int | None = None,
        status: str | None = None,
        blood_group: str | None = None,
        gender: str | None = None,
        search: str | None = None,
        referred_by_id: int | None = None,
        current_user = None,
    ):
        if start_date and end_date and start_date > end_date:
            raise BadRequestException("Start date cannot be greater than end date")

        hospital_id = self._resolve_tenant_hospital_id(current_user)

        # Validate doctor_id if provided
        if doctor_id is not None:
            from app.repositories.doctor_repository import DoctorRepository
            from app.core.exceptions import NotFoundException
            doctor = await DoctorRepository(self.db).get_by_id(doctor_id, hospital_id=hospital_id)
            if not doctor:
                raise NotFoundException("Doctor not found")

        # Resolve nurse_id if role is Nurse
        nurse_id = None
        if current_user and current_user.role and current_user.role.name.lower() == "nurse":
            from app.models.nurse_model import Nurse
            from sqlalchemy import select
            res = await self.db.execute(select(Nurse.id).where(Nurse.user_id == current_user.id))
            nurse_id = res.scalar_one_or_none()
            if nurse_id is None:
                return {
                    "items": [],
                    "total": 0,
                    "page": page,
                    "size": size,
                    "pages": 0,
                    "active_count": 0,
                    "inactive_count": 0,
                    "new_today": 0,
                    "this_month": 0,
                    "ipd": 0,
                    "opd": 0,
                    "today_discharge": 0,
                }

        # Resolve allowed_patient_ids if role is Patient (auto-filters by user's phone/family)
        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and len(allowed_patient_ids) == 0:
            return {
                "items": [],
                "total": 0,
                "page": page,
                "size": size,
                "pages": 0,
                "active_count": 0,
                "inactive_count": 0,
                "new_today": 0,
            }

        skip = (page - 1) * size
        items = await self.repo.list_all(
            skip=skip,
            limit=size,
            sort_by=sort_by,
            sort_order=sort_order,
            start_date=start_date,
            end_date=end_date,
            nurse_id=nurse_id,
            allowed_patient_ids=allowed_patient_ids,
            hospital_id=hospital_id,
            doctor_id=doctor_id,
            status=status,
            blood_group=blood_group,
            gender=gender,
            search=search,
            referred_by_id=referred_by_id,
        )
        total = await self.repo.count_all(
            start_date=start_date,
            end_date=end_date,
            nurse_id=nurse_id,
            allowed_patient_ids=allowed_patient_ids,
            hospital_id=hospital_id,
            doctor_id=doctor_id,
            status=status,
            blood_group=blood_group,
            gender=gender,
            search=search,
            referred_by_id=referred_by_id,
        )
        
        patient_responses = [PatientResponse.model_validate(p) for p in items]
        patient_ids = [p.id for p in items]
        await self._enrich_assigned_patients(patient_responses, patient_ids, current_user)

        paginated = build_paginated_result(
            patient_responses, total, page, size
        )
        stats = await self.repo.get_patient_stats(nurse_id=nurse_id, allowed_patient_ids=allowed_patient_ids, hospital_id=hospital_id, doctor_id=doctor_id)
        return {
            "items": paginated.items,
            "total": paginated.total,
            "page": paginated.page,
            "size": paginated.size,
            "pages": paginated.pages,
            **stats
        }

    async def get_by_id(self, patient_id: int, current_user = None, hospital_id: int | None = None) -> PatientResponse:
        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient_id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        resolved_hospital_id = self._resolve_tenant_hospital_id(current_user, hospital_id)
        patient = await self.repo.get_by_id(patient_id, hospital_id=resolved_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")
        lab_history = []
        if hasattr(self.repo, "get_patient_lab_history"):
            lab_history = await self.repo.get_patient_lab_history(patient_id)
        res = PatientResponse.model_validate(patient)
        res.lab_history = lab_history
        return res

    async def create(
        self,
        data: PatientCreate,
        user_id: int,
        consent_file: UploadFile | None = None,
        current_user = None,
        hospital_id: int | None = None,
        notify_admins: bool = False,
        allow_duplicate_phone: bool = False,
    ) -> PatientCreateResponse:
        from app.core.constants import UserRole
        from app.core.dependencies import validate_tenant_body_match
        role_name = current_user.role.name if (current_user and current_user.role) else ""
        if role_name != UserRole.SUPER_ADMIN and current_user is not None:
            resolved_hospital_id = self._resolve_tenant_hospital_id(current_user)
        else:
            resolved_hospital_id = hospital_id if hospital_id is not None else self._resolve_tenant_hospital_id(current_user)

        if resolved_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for patient creation.")

        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, resolved_hospital_id)

        hospital_id = resolved_hospital_id

        if data.phone and not allow_duplicate_phone:
            existing_phone = await self.repo.get_by_phone(data.phone, hospital_id=hospital_id)
            if existing_phone:
                raise ConflictException("Patient with this phone number already exists")

        from app.models.user_model import User
        from app.utils.phone_utils import indian_mobile_last10
        from sqlalchemy import func, or_, select

        # Auto-link user_id if this patient already registered a user account
        user_match_id = None
        user_conditions = []
        if data.phone:
            user_conditions.append(User.phone == data.phone)
            last10 = indian_mobile_last10(data.phone)
            if last10 and len(last10) == 10:
                user_conditions.append(User.phone.like(f"%{last10}%"))
        if data.email:
            user_conditions.append(func.lower(User.email) == data.email.strip().lower())

        if user_conditions:
            matched_user = await self.db.scalar(
                select(User).where(or_(*user_conditions)).order_by(User.id.asc()).limit(1)
            )
            if matched_user:
                user_match_id = matched_user.id
                if getattr(matched_user, "hospital_id", None) is None and isinstance(hospital_id, int):
                    matched_user.hospital_id = hospital_id

        from app.services.referrer_service import ReferrerService

        if hospital_id is not None:
            from app.services.subscription_service import SubscriptionService

            await SubscriptionService(self.db).enforce_patient_limit(hospital_id)

        referred_by_id = await ReferrerService(self.db).resolve_for_patient(
            hospital_id,
            referred_by_id=data.referred_by_id,
            referred_by=data.referred_by,
        )

        if data.assigned_doctor_id is not None:
            from app.models.doctor_model import Doctor

            assigned_doctor = await self.db.scalar(
                select(Doctor)
                .outerjoin(User, Doctor.user_id == User.id)
                .where(
                    Doctor.id == data.assigned_doctor_id,
                    Doctor.hospital_id == hospital_id,
                    Doctor.is_deleted.is_(False),
                    or_(Doctor.user_id.is_(None), User.is_active.is_(True)),
                )
            )
            if not assigned_doctor:
                raise NotFoundException("Selected doctor not found or inactive in this hospital")

        patient_data_dict = data.model_dump(exclude={"referred_by", "referred_by_id"})
        patient_data_dict["user_id"] = user_match_id
        patient_data_dict["hospital_id"] = hospital_id
        patient_data_dict["referred_by_id"] = referred_by_id

        max_code_attempts = 5
        patient = None
        for attempt in range(max_code_attempts):
            patient = Patient(patient_code=generate_mrn(), **patient_data_dict)
            sp = self._begin_savepoint()
            try:
                if sp is not None:
                    async with sp:
                        patient = await self.repo.create(patient)
                else:
                    patient = await self.repo.create(patient)
                break
            except IntegrityError as exc:
                if self._is_patient_code_duplicate_error(exc) and attempt < max_code_attempts - 1:
                    continue
                raise
        if not getattr(patient, "barcode_number", None):
            from app.utils.barcode_utils import assign_patient_barcode
            await assign_patient_barcode(self.db, patient)
        if referred_by_id:
            await self.db.refresh(patient, attribute_names=["referrer"])
        if patient.assigned_doctor_id:
            await self.db.refresh(patient, attribute_names=["assigned_doctor"])

        if consent_file:
            file_path = await save_upload_file(consent_file, settings.UPLOAD_DIR)
            doc = PatientDocument(
                patient_id=patient.id,
                hospital_id=patient.hospital_id,
                document_name=consent_file.filename or "consent_form",
                document_type="Consent Form",
                file_path=file_path,
                uploaded_by=user_id,
            )
            await self.repo.add_document(doc)
        await self.audit_repo.create("create", "patients", user_id=user_id, resource_id=str(patient.id))
        if notify_admins and hospital_id is not None:
            try:
                from app.services.notification_service import NotificationService

                full_name = f"{patient.first_name} {patient.last_name}".strip() or patient.patient_code
                await NotificationService(self.db).notify_patient_registered(
                    hospital_id=hospital_id,
                    patient_id=patient.id,
                    patient_name=full_name,
                    patient_code=patient.patient_code,
                )
            except Exception as exc:
                import logging

                logging.getLogger(__name__).warning(
                    "Failed to dispatch patient registration notification for patient %s: %s",
                    patient.id,
                    exc,
                )
        return PatientCreateResponse.model_validate(patient)

    async def update(self, patient_id: int, data: PatientUpdate, user_id: int, current_user = None, hospital_id: int | None = None) -> PatientResponse:
        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient_id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        target_hospital_id = hospital_id if hospital_id is not None else self._resolve_tenant_hospital_id(current_user)
        patient = await self.repo.get_by_id(patient_id, hospital_id=target_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")

        if getattr(data, "hospital_id", None) is not None:
            from app.core.dependencies import validate_tenant_body_match
            validate_tenant_body_match(data.hospital_id, target_hospital_id or patient.hospital_id)

        if data.phone is not None and data.phone != patient.phone:
            existing_phone = await self.repo.get_by_phone(data.phone, hospital_id=target_hospital_id)
            if existing_phone:
                raise ConflictException("Patient with this phone number already exists")

        if data.email is not None and data.email != patient.email:
            existing_email = await self.repo.get_by_email(data.email, hospital_id=target_hospital_id)
            if existing_email:
                raise ConflictException("Patient with this email already exists")

        payload = data.model_dump(exclude_unset=True, exclude={"referred_by"})
        if "referred_by_id" in payload or data.referred_by is not None:
            from app.services.referrer_service import ReferrerService

            payload["referred_by_id"] = await ReferrerService(self.db).resolve_for_patient(
                target_hospital_id or patient.hospital_id,
                referred_by_id=payload.get("referred_by_id"),
                referred_by=data.referred_by,
            )
        for key, value in payload.items():
            setattr(patient, key, value)
        patient = await self.repo.update(patient)
        if patient.referred_by_id:
            await self.db.refresh(patient, attribute_names=["referrer"])
        await self.audit_repo.create("update", "patients", user_id=user_id, resource_id=str(patient.id))
        return PatientResponse.model_validate(patient)

    async def delete(self, patient_id: int, user_id: int, current_user = None, hospital_id: int | None = None) -> None:
        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient_id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        target_hospital_id = hospital_id if hospital_id is not None else self._resolve_tenant_hospital_id(current_user)
        patient = await self.repo.get_by_id(patient_id, hospital_id=target_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")
        await self.repo.soft_delete(patient)
        
        # Free any beds allocated to this patient
        from app.models.bed_allocation_model import Bed, BedActivityLog
        from sqlalchemy import select
        result = await self.db.execute(select(Bed).where(Bed.patient_id == patient_id))
        beds = result.scalars().all()
        for bed in beds:
            bed.status = "Available"
            bed.patient_id = None
            bed.allocation_time = None
            bed.admission_date = None
            
            # Log the release activity
            log = BedActivityLog(
                type="release",
                message=f"Automatically released Bed {bed.name} because patient {patient.first_name} {patient.last_name} was deleted.",
                floor_id=None,
                room_id=bed.room_id,
                bed_id=bed.id,
                patient_id=patient_id,
                hospital_id=hospital_id,
            )
            self.db.add(log)
            
        if patient.user_id:
            from app.models.user_model import User
            user = await self.db.get(User, patient.user_id)
            if user:
                user.is_active = False
        await self.audit_repo.create("delete", "patients", user_id=user_id, resource_id=str(patient.id))

    async def search(self, q: str, page: int = 1, size: int = 20, current_user = None):
        hospital_id = self._resolve_tenant_hospital_id(current_user)
        nurse_id = None
        if current_user and current_user.role and current_user.role.name.lower() == "nurse":
            from app.models.nurse_model import Nurse
            from sqlalchemy import select
            res = await self.db.execute(select(Nurse.id).where(Nurse.user_id == current_user.id))
            nurse_id = res.scalar_one_or_none()
            if nurse_id is None:
                return build_paginated_result([], 0, page, size)

        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and len(allowed_patient_ids) == 0:
            return build_paginated_result([], 0, page, size)

        skip = (page - 1) * size
        items = await self.repo.search(q, skip=skip, limit=size, nurse_id=nurse_id, allowed_patient_ids=allowed_patient_ids, hospital_id=hospital_id)
        total = await self.repo.count_search(q, nurse_id=nurse_id, allowed_patient_ids=allowed_patient_ids, hospital_id=hospital_id)
        
        patient_responses = [PatientResponse.model_validate(p) for p in items]
        patient_ids = [p.id for p in items]
        await self._enrich_assigned_patients(patient_responses, patient_ids, current_user)

        return build_paginated_result(
            patient_responses, total, page, size
        )

    async def filter_patients(
        self,
        gender: str | None = None,
        blood_group: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
        current_user = None,
    ):
        hospital_id = self._resolve_tenant_hospital_id(current_user)
        nurse_id = None
        if current_user and current_user.role and current_user.role.name.lower() == "nurse":
            from app.models.nurse_model import Nurse
            from sqlalchemy import select
            res = await self.db.execute(select(Nurse.id).where(Nurse.user_id == current_user.id))
            nurse_id = res.scalar_one_or_none()
            if nurse_id is None:
                return build_paginated_result([], 0, page, size)

        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and len(allowed_patient_ids) == 0:
            return build_paginated_result([], 0, page, size)

        skip = (page - 1) * size
        items = await self.repo.filter_patients(
            gender=gender, blood_group=blood_group, status=status,
            skip=skip, limit=size, nurse_id=nurse_id, allowed_patient_ids=allowed_patient_ids,
            hospital_id=hospital_id,
        )
        total = await self.repo.count_filter(
            gender=gender, blood_group=blood_group, status=status,
            nurse_id=nurse_id, allowed_patient_ids=allowed_patient_ids,
            hospital_id=hospital_id,
        )
        
        patient_responses = [PatientResponse.model_validate(p) for p in items]
        patient_ids = [p.id for p in items]
        await self._enrich_assigned_patients(patient_responses, patient_ids, current_user)

        return build_paginated_result(
            patient_responses, total, page, size
        )

    async def get_appointments(self, patient_id: int, current_user = None):
        await self.get_by_id(patient_id, current_user=current_user)
        from app.schemas.appointment_schema import AppointmentResponse

        appointments = await self.repo.get_appointments(patient_id)
        return [AppointmentResponse.model_validate(a) for a in appointments]

    async def get_history(self, patient_id: int, current_user = None):
        return await self.get_appointments(patient_id, current_user=current_user)

    async def add_family_member(self, patient_id: int, data: FamilyMemberCreate, user_id: int, current_user = None) -> FamilyMemberResponse:
        await self.get_by_id(patient_id, current_user=current_user)
        member = FamilyMember(patient_id=patient_id, **data.model_dump())
        member = await self.repo.add_family_member(member)
        await self.audit_repo.create("create", "family_members", user_id=user_id, resource_id=str(member.id))
        return FamilyMemberResponse.model_validate(member)

    async def list_family_members(self, patient_id: int, current_user = None) -> list[FamilyMemberResponse]:
        await self.get_by_id(patient_id, current_user=current_user)
        members = await self.repo.list_family_members(patient_id)
        return [FamilyMemberResponse.model_validate(m) for m in members]

    async def upload_document(
        self, patient_id: int, file: UploadFile, document_type: str, user_id: int, current_user = None, hospital_id: int | None = None
    ) -> PatientDocumentResponse:
        target_hospital_id = hospital_id if hospital_id is not None else self._resolve_tenant_hospital_id(current_user)
        patient = await self.get_by_id(patient_id, current_user=current_user, hospital_id=target_hospital_id)
        effective_hospital_id = target_hospital_id or (patient.hospital_id if hasattr(patient, "hospital_id") else None)
        if target_hospital_id and getattr(patient, "hospital_id", None) and patient.hospital_id != target_hospital_id:
            raise ForbiddenException("Access to patient from another hospital is forbidden")
        file_path = await save_upload_file(file, settings.UPLOAD_DIR)
        doc = PatientDocument(
            patient_id=patient_id,
            hospital_id=effective_hospital_id,
            document_name=file.filename or "document",
            document_type=document_type,
            file_path=file_path,
            uploaded_by=user_id,
        )
        doc = await self.repo.add_document(doc)
        await self.audit_repo.create("upload", "patient_documents", user_id=user_id, resource_id=str(doc.id))
        return PatientDocumentResponse.model_validate(doc)

    async def list_documents(self, patient_id: int, current_user = None) -> list[PatientDocumentResponse]:
        await self.get_by_id(patient_id, current_user=current_user)
        hospital_id = self._resolve_tenant_hospital_id(current_user)
        docs = await self.repo.list_documents(patient_id, hospital_id=hospital_id)
        return [PatientDocumentResponse.model_validate(d) for d in docs]

    async def get_document(self, patient_id: int, document_id: int, current_user = None) -> PatientDocument:
        await self.get_by_id(patient_id, current_user=current_user)
        hospital_id = self._resolve_tenant_hospital_id(current_user)
        doc = await self.repo.get_document(document_id, hospital_id=hospital_id)
        if not doc:
            raise NotFoundException("Document not found")
        if doc.patient_id != patient_id:
            raise BadRequestException("Document does not belong to this patient")
        return doc

    async def delete_document(self, patient_id: int, document_id: int, user_id: int, current_user = None) -> None:
        doc = await self.get_document(patient_id, document_id, current_user=current_user)
        import os
        if os.path.exists(doc.file_path):
            try:
                os.remove(doc.file_path)
            except Exception:
                pass
        await self.repo.delete_document(doc)
        await self.audit_repo.create("delete", "patient_documents", user_id=user_id, resource_id=str(document_id))

    async def delete_family_member(self, patient_id: int, member_id: int, user_id: int, current_user = None) -> None:
        await self.get_by_id(patient_id, current_user=current_user)
        member = await self.repo.get_family_member(member_id)
        if not member:
            raise NotFoundException("Family member not found")
        if member.patient_id != patient_id:
            raise BadRequestException("Family member does not belong to this patient")
        await self.repo.delete_family_member(member)
        await self.audit_repo.create("delete", "family_members", user_id=user_id, resource_id=str(member_id))
        if member.patient_id != patient_id:
            raise BadRequestException("Family member does not belong to this patient")
        await self.repo.delete_family_member(member)
        await self.audit_repo.create("delete", "family_members", user_id=user_id, resource_id=str(member_id))

    async def generate_patient_bulk_template(self, hospital_id: int | None = None):
        from io import BytesIO
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Patient Bulk Template"

        headers = [
            "Patient_no",
            "First Name *", "Last Name *", "Gender", "Date of Birth", "Blood Group", 
            "Marital Status", "Phone", "Email", "Address", "City", "State", 
            "Pincode", "Emergency Contact Name", "Emergency Contact Number", 
            "Allergies", "Medical History", "Chronic Disease",
            "Personal History", "Family History", "Diagnosis",
            "Weight (kg)", "Blood Pressure", 
            "Insurance Provider", "Insurance Number", "Status", "Preferred Language"
        ]
        ws.append(headers)

        ws.append([
            "P-1001",
            "John", "Doe", "Male", "1985-05-15", "O+", "Married", "9876543210", 
            "john.doe@example.com", "123 Health Street", "Mumbai", "Maharashtra", 
            "400001", "Jane Doe", "9876543211", "Peanuts", "Hypertension", "None",
            "Non-smoker", "None", "Routine Checkup", 70.5, "120/80", "Star Health", "SH123456", "active", "English"
        ])

        mandatory_fill = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
        mandatory_font = Font(name="Calibri", size=11, bold=True, color="9C0006")

        optional_fill = PatternFill(start_color="DCE6F1", end_color="DCE6F1", fill_type="solid")
        optional_font = Font(name="Calibri", size=11, bold=True, color="1F497D")

        thin_border = Border(
            left=Side(style="thin", color="D9D9D9"),
            right=Side(style="thin", color="D9D9D9"),
            top=Side(style="thin", color="D9D9D9"),
            bottom=Side(style="thin", color="D9D9D9"),
        )

        ws.row_dimensions[1].height = 28

        for cell in ws[1]:
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = thin_border
            if "*" in str(cell.value):
                cell.fill = mandatory_fill
                cell.font = mandatory_font
            else:
                cell.fill = optional_fill
                cell.font = optional_font

        for col in ws.columns:
            max_len = max(len(str(cell.value or "")) for cell in col)
            col_letter = get_column_letter(col[0].column)
            ws.column_dimensions[col_letter].width = max(max_len + 4, 15)

        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    @staticmethod
    def _normalize_excel_scalar(val: object) -> str | None:
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, int):
            return str(val)
        if isinstance(val, float):
            if val.is_integer():
                return str(int(val))
            return str(val).strip()
        cleaned = str(val).strip()
        if not cleaned or cleaned.lower() in ("none", "null", "nan"):
            return None
        return cleaned

    @classmethod
    def _normalize_excel_phone(cls, val: object) -> str | None:
        import re

        raw = cls._normalize_excel_scalar(val)
        if not raw:
            return None
        if re.fullmatch(r"\d+\.0+", raw):
            raw = raw.split(".", 1)[0]

        parts = [p.strip() for p in re.split(r"[,;/|]+", raw) if p and p.strip()]
        candidates: list[str] = []
        for part in parts or [raw]:
            compact = re.sub(r"[\s\-().]", "", part)
            if compact.startswith("+91") and len(compact) == 13 and compact[3:].isdigit():
                candidates.append(compact[3:])
            elif compact.startswith("91") and len(compact) == 12 and compact[2:].isdigit():
                candidates.append(compact[2:])
            elif compact.startswith("0") and len(compact) == 11 and compact[1:].isdigit():
                candidates.append(compact[1:])
            else:
                candidates.append(compact)

        for cand in candidates:
            if re.fullmatch(r"[6-9]\d{9}", cand):
                return cand
        return candidates[0] if candidates else None

    @classmethod
    def _normalize_excel_gender(cls, val: object) -> str | None:
        raw = cls._normalize_excel_scalar(val)
        if not raw:
            return None
        mapping = {"m": "Male", "male": "Male", "f": "Female", "female": "Female", "o": "Other", "other": "Other"}
        return mapping.get(raw.lower(), raw)

    _BULK_HEADER_MAPPING = {
        "patient_no": "patient_no",
        "patient no": "patient_no",
        "patientno": "patient_no",
        "first name": "first_name",
        "f_name": "first_name",
        "first_name": "first_name",
        "middle name": "middle_name",
        "middle_name": "middle_name",
        "m_name": "middle_name",
        "last name": "last_name",
        "l_name": "last_name",
        "last_name": "last_name",
        "gender": "gender",
        "sex": "gender",
        "date of birth": "dob",
        "dob": "dob",
        "blood group": "blood_group",
        "marital status": "marital_status",
        "phone": "phone",
        "tel_no": "phone",
        "email": "email",
        "address": "address",
        "city": "city",
        "state": "state",
        "pincode": "pincode",
        "emergency contact name": "emergency_contact_name",
        "emergency contact number": "emergency_contact_number",
        "allergies": "allergies",
        "medical history": "medical_history",
        "chronic disease": "chronic_disease",
        "personal history": "personal_history",
        "personal_history": "personal_history",
        "family history": "family_history",
        "family_history": "family_history",
        "diagnosis": "diagnosis",
        "weight": "weight",
        "weight (kg)": "weight",
        "weight(kg)": "weight",
        "blood pressure": "blood_pressure",
        "blood_pressure": "blood_pressure",
        "bp": "blood_pressure",
        "insurance provider": "insurance_provider",
        "insurance_number": "insurance_number",
        "insurance number": "insurance_number",
        "status": "status",
        "preferred language": "preferred_language",
        "lang": "preferred_language",
    }

    _BULK_DATE_FORMATS = (
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%m/%d/%Y",
        "%d-%m-%Y",
        "%Y/%m/%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
    )

    _BULK_BATCH_SIZE = 250
    _BULK_MAX_STORED_ERRORS = 500

    @classmethod
    def _extract_and_validate_bulk_headers(cls, header_row) -> list[str]:
        if not header_row:
            raise BadRequestException("The uploaded file is empty or has no headers.")
        headers = [str(h).replace("*", "").strip().lower() if h is not None else "" for h in header_row]
        mapped_headers = {cls._BULK_HEADER_MAPPING[h] for h in headers if h in cls._BULK_HEADER_MAPPING}
        if not {"first_name", "last_name"}.issubset(mapped_headers):
            raise BadRequestException("Missing required headers in the upload template.")
        return headers

    @classmethod
    def _parse_bulk_patient_row(cls, headers: list[str], row, hospital_id: int | None) -> PatientCreate:
        from datetime import date as _date, datetime as _datetime

        row_dict: dict = {}
        for header, val in zip(headers, row):
            mapped_key = cls._BULK_HEADER_MAPPING.get(header)
            if not mapped_key:
                continue
            if mapped_key == "weight":
                scalar = cls._normalize_excel_scalar(val)
                if scalar is None:
                    row_dict[mapped_key] = None
                else:
                    try:
                        row_dict[mapped_key] = float(val)
                    except (ValueError, TypeError):
                        row_dict[mapped_key] = scalar
            elif mapped_key in ("phone", "emergency_contact_number"):
                row_dict[mapped_key] = cls._normalize_excel_phone(val)
            elif mapped_key == "gender":
                row_dict[mapped_key] = cls._normalize_excel_gender(val)
            elif mapped_key == "dob" and isinstance(val, (_datetime, _date)):
                row_dict[mapped_key] = val.date() if isinstance(val, _datetime) else val
            elif mapped_key in ("first_name", "middle_name", "last_name"):
                scalar = cls._normalize_excel_scalar(val)
                row_dict[mapped_key] = " ".join(scalar.split()) if scalar else None
            else:
                row_dict[mapped_key] = cls._normalize_excel_scalar(val)

        middle_name = row_dict.pop("middle_name", None)
        if middle_name and row_dict.get("first_name"):
            row_dict["first_name"] = f"{row_dict['first_name']} {middle_name}".strip()

        if not row_dict.get("first_name"):
            row_dict["first_name"] = "Unknown"
        if row_dict.get("last_name") is None:
            row_dict["last_name"] = ""
        if not row_dict.get("diagnosis"):
            row_dict["diagnosis"] = ""
        if not row_dict.get("status"):
            row_dict["status"] = "active"
        if hospital_id is not None:
            row_dict["hospital_id"] = hospital_id

        dob_raw = row_dict.get("dob")
        if dob_raw:
            if isinstance(dob_raw, _datetime):
                row_dict["dob"] = dob_raw.date()
            elif isinstance(dob_raw, _date):
                row_dict["dob"] = dob_raw
            else:
                for fmt in cls._BULK_DATE_FORMATS:
                    try:
                        row_dict["dob"] = _datetime.strptime(dob_raw, fmt).date()
                        break
                    except ValueError:
                        continue
                else:
                    raise BadRequestException(f"Invalid date format '{dob_raw}'. Expected YYYY-MM-DD.")

        return PatientCreate.model_validate(row_dict, context={"bulk_import": True})

    @staticmethod
    def _build_bulk_job_response(job: PatientBulkUploadJob, *, include_errors: bool = True):
        from app.schemas.patient_schema import (
            PatientBulkUploadErrorItem,
            PatientBulkUploadJobResponse,
            PatientBulkUploadJobSummaryResponse,
        )

        progress = (
            round((job.processed_rows / job.total_rows) * 100.0, 2)
            if job.total_rows and job.total_rows > 0
            else (100.0 if job.status == "COMPLETED" else 0.0)
        )
        base_kwargs = {
            "job_id": job.job_id,
            "status": job.status,
            "filename": job.filename,
            "hospital_id": job.hospital_id,
            "uploaded_by": job.uploaded_by,
            "total_rows": job.total_rows or 0,
            "processed_rows": job.processed_rows or 0,
            "created": job.created_count or 0,
            "failed": job.failed_count or 0,
            "error_message": job.error_message,
            "progress_percent": min(progress, 100.0),
            "started_at": job.started_at,
            "completed_at": job.completed_at,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
        }
        if include_errors:
            raw_errors = job.errors_json or []
            parsed_errors = [
                PatientBulkUploadErrorItem(row=int(e.get("row", 0)), error=str(e.get("error", "")))
                for e in raw_errors
                if isinstance(e, dict)
            ]
            return PatientBulkUploadJobResponse(**base_kwargs, errors=parsed_errors)
        return PatientBulkUploadJobSummaryResponse(**base_kwargs)

    @staticmethod
    def _bulk_upload_dir() -> str:
        import os

        path = os.path.join(settings.UPLOAD_DIR, "bulk_uploads")
        os.makedirs(path, exist_ok=True)
        return path

    @staticmethod
    def _safe_remove_file(file_path: str | None) -> None:
        import os

        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass

    async def enqueue_bulk_upload(
        self,
        file,
        user_id: int,
        current_user=None,
        hospital_id: int | None = None,
        background_tasks=None,
    ):
        """Persist uploaded Excel, create a tracking job, and enqueue Celery processing."""
        import logging
        import os
        import uuid
        from io import BytesIO
        import openpyxl
        from app.core.constants import UserRole
        from app.core.exceptions import ServiceUnavailableException
        from app.schemas.patient_schema import PatientBulkUploadQueuedResponse
        from app.utils.helpers import utc_now

        role_name = current_user.role.name if (current_user and current_user.role) else ""
        if role_name != UserRole.SUPER_ADMIN and current_user is not None:
            hospital_id = self._resolve_tenant_hospital_id(current_user)
        elif hospital_id is None and current_user is not None:
            hospital_id = self._resolve_tenant_hospital_id(current_user)

        contents = await file.read()
        if not contents:
            raise BadRequestException("The uploaded file is empty.")

        # Validate headers and count data rows up front so invalid files fail immediately with 400.
        try:
            wb = openpyxl.load_workbook(BytesIO(contents), read_only=True, data_only=True)
        except Exception as exc:
            raise BadRequestException(f"Invalid Excel file: {exc}")

        try:
            ws = wb.active
            rows_iter = ws.iter_rows(values_only=True)
            header_row = next(rows_iter, None)
            self._extract_and_validate_bulk_headers(header_row)
            total_rows = sum(1 for row in rows_iter if any(cell is not None for cell in row))
        finally:
            wb.close()

        job_id = f"PBULK-{uuid.uuid4().hex}"
        file_path = os.path.join(self._bulk_upload_dir(), f"{job_id}.xlsx")
        with open(file_path, "wb") as fp:
            fp.write(contents)

        filename = os.path.basename(getattr(file, "filename", None) or "patients.xlsx")[:255]
        job = PatientBulkUploadJob(
            job_id=job_id,
            hospital_id=hospital_id,
            uploaded_by=user_id,
            filename=filename,
            file_path=file_path,
            status="QUEUED",
            total_rows=total_rows,
            processed_rows=0,
            created_count=0,
            failed_count=0,
            errors_json=[],
            created_at=utc_now(),
        )
        self.db.add(job)
        commit_fn = getattr(self.db, "commit", None)
        try:
            await self.db.flush()
            if callable(commit_fn):
                res = commit_fn()
                if hasattr(res, "__await__"):
                    await res
        except Exception:
            self._safe_remove_file(file_path)
            raise

        try:
            from app.tasks.patient_tasks import process_patient_bulk_upload_task

            async_result = process_patient_bulk_upload_task.delay(job_id)
            task_id = getattr(async_result, "id", None)
            if task_id:
                job.celery_task_id = str(task_id)[:100]
                await self.db.flush()
                if callable(commit_fn):
                    res = commit_fn()
                    if hasattr(res, "__await__"):
                        await res
        except Exception as exc:
            if background_tasks is not None:
                from app.tasks.patient_tasks import _process_patient_bulk_upload

                logging.getLogger(__name__).warning(
                    "Celery broker unavailable for bulk upload job %s (%s); falling back to in-process BackgroundTasks.",
                    job_id,
                    exc,
                )
                background_tasks.add_task(_process_patient_bulk_upload, job_id)
            else:
                self._safe_remove_file(file_path)
                job.status = "FAILED"
                job.error_message = f"Failed to enqueue background upload job: {exc}"
                job.completed_at = utc_now()
                await self.db.flush()
                if callable(commit_fn):
                    res = commit_fn()
                    if hasattr(res, "__await__"):
                        await res
                raise ServiceUnavailableException(
                    "Background bulk upload queue is currently unavailable. Please ensure Redis and Celery worker are running."
                )

        return PatientBulkUploadQueuedResponse(
            job_id=job.job_id,
            status=job.status,
            filename=job.filename,
            hospital_id=job.hospital_id,
            total_rows=job.total_rows,
            created_at=job.created_at,
        )

    async def get_bulk_upload_job(
        self,
        job_id: str,
        current_user=None,
        hospital_id: int | None = None,
    ):
        from sqlalchemy import select
        from app.core.constants import UserRole

        role_name = current_user.role.name if (current_user and current_user.role) else ""
        if role_name != UserRole.SUPER_ADMIN and current_user is not None:
            resolved_hospital_id = self._resolve_tenant_hospital_id(current_user)
        else:
            resolved_hospital_id = hospital_id if hospital_id is not None else self._resolve_tenant_hospital_id(current_user)

        stmt = select(PatientBulkUploadJob).where(PatientBulkUploadJob.job_id == job_id)
        if resolved_hospital_id is not None and role_name != UserRole.SUPER_ADMIN:
            stmt = stmt.where(PatientBulkUploadJob.hospital_id == resolved_hospital_id)
        job = (await self.db.execute(stmt)).scalar_one_or_none()
        if not job:
            raise NotFoundException("Bulk upload job not found")
        return self._build_bulk_job_response(job, include_errors=True)

    async def list_bulk_upload_jobs(
        self,
        page: int = 1,
        size: int = 20,
        current_user=None,
        hospital_id: int | None = None,
    ):
        from sqlalchemy import func, select
        from app.core.constants import UserRole

        role_name = current_user.role.name if (current_user and current_user.role) else ""
        if role_name != UserRole.SUPER_ADMIN and current_user is not None:
            resolved_hospital_id = self._resolve_tenant_hospital_id(current_user)
        else:
            resolved_hospital_id = hospital_id if hospital_id is not None else self._resolve_tenant_hospital_id(current_user)

        base = select(PatientBulkUploadJob)
        count_stmt = select(func.count()).select_from(PatientBulkUploadJob)
        if resolved_hospital_id is not None:
            base = base.where(PatientBulkUploadJob.hospital_id == resolved_hospital_id)
            count_stmt = count_stmt.where(PatientBulkUploadJob.hospital_id == resolved_hospital_id)

        total = (await self.db.scalar(count_stmt)) or 0
        skip = (page - 1) * size
        rows = (
            await self.db.execute(
                base.order_by(PatientBulkUploadJob.created_at.desc(), PatientBulkUploadJob.id.desc())
                .offset(skip)
                .limit(size)
            )
        ).scalars().all()
        items = [self._build_bulk_job_response(job, include_errors=False) for job in rows]
        return build_paginated_result(items, total, page, size)

    async def _preload_bulk_user_matches(
        self,
        parsed_items: list[tuple[int, PatientCreate]],
    ) -> tuple[dict[str, int], dict[str, int]]:
        """Batch-resolve User IDs by phone/email for a chunk without full-table LIKE scans."""
        from sqlalchemy import func, or_, select
        from app.models.user_model import User
        from app.utils.phone_utils import indian_mobile_last10

        phone_candidates: set[str] = set()
        email_candidates: set[str] = set()
        for _, item in parsed_items:
            if item.phone:
                phone_candidates.add(item.phone)
                last10 = indian_mobile_last10(item.phone)
                if last10 and len(last10) == 10:
                    phone_candidates.update({last10, f"+91{last10}", f"91{last10}", f"0{last10}"})
            if item.email:
                email_candidates.add(item.email.strip().lower())

        conditions = []
        if phone_candidates:
            conditions.append(User.phone.in_(list(phone_candidates)))
        if email_candidates:
            conditions.append(func.lower(User.email).in_(list(email_candidates)))
        if not conditions:
            return {}, {}

        rows = (
            await self.db.execute(
                select(User.id, User.phone, User.email)
                .where(or_(*conditions))
                .order_by(User.id.asc())
            )
        ).all()

        phone_map: dict[str, int] = {}
        email_map: dict[str, int] = {}
        for uid, phone, email in rows:
            if phone:
                phone_map.setdefault(phone, uid)
                last10 = indian_mobile_last10(phone)
                if last10 and len(last10) == 10:
                    phone_map.setdefault(last10, uid)
            if email:
                email_map.setdefault(email.strip().lower(), uid)
        return phone_map, email_map

    async def _flush_bulk_patient_batch(
        self,
        batch_items: list[tuple[int, PatientCreate]],
        hospital_id: int | None,
        errors: list[dict],
    ) -> tuple[int, int]:
        """Insert a batch of validated patients quickly; fall back to per-row savepoints on error."""
        from app.utils.barcode_utils import format_patient_barcode
        from app.utils.phone_utils import indian_mobile_last10

        if not batch_items:
            return 0, 0

        phone_map, email_map = await self._preload_bulk_user_matches(batch_items)

        def _build_patient_dict(item: PatientCreate) -> dict:
            user_match_id = None
            if item.phone:
                user_match_id = phone_map.get(item.phone)
                if user_match_id is None:
                    last10 = indian_mobile_last10(item.phone)
                    if last10:
                        user_match_id = phone_map.get(last10)
            if user_match_id is None and item.email:
                user_match_id = email_map.get(item.email.strip().lower())

            data_dict = item.model_dump(exclude={"referred_by", "referred_by_id"})
            data_dict["user_id"] = user_match_id
            data_dict["hospital_id"] = hospital_id
            data_dict["referred_by_id"] = None
            return data_dict

        # Fast path: single batched insert + single batched barcode update
        sp = self._begin_savepoint()
        try:
            patients = [
                Patient(patient_code=generate_mrn(), **_build_patient_dict(item))
                for _, item in batch_items
            ]
            if sp is not None:
                async with sp:
                    self.db.add_all(patients)
                    await self.db.flush()
                    for p in patients:
                        if isinstance(getattr(p, "id", None), int) and p.id > 0 and not p.barcode_number:
                            p.barcode_number = format_patient_barcode(p.id)
                    await self.db.flush()
            else:
                self.db.add_all(patients)
                await self.db.flush()
                for p in patients:
                    if isinstance(getattr(p, "id", None), int) and p.id > 0 and not p.barcode_number:
                        p.barcode_number = format_patient_barcode(p.id)
                await self.db.flush()
            return len(patients), 0
        except Exception:
            # Fallback: isolate bad row(s) with per-row savepoint + patient_code collision retry
            batch_created = 0
            batch_failed = 0
            for row_idx, item in batch_items:
                data_dict = _build_patient_dict(item)
                row_ok = False
                row_err: str | None = None
                for attempt in range(5):
                    patient = Patient(patient_code=generate_mrn(), **data_dict)
                    row_sp = self._begin_savepoint()
                    try:
                        if row_sp is not None:
                            async with row_sp:
                                self.db.add(patient)
                                await self.db.flush()
                                if isinstance(getattr(patient, "id", None), int) and patient.id > 0 and not patient.barcode_number:
                                    patient.barcode_number = format_patient_barcode(patient.id)
                                await self.db.flush()
                        else:
                            self.db.add(patient)
                            await self.db.flush()
                            if isinstance(getattr(patient, "id", None), int) and patient.id > 0 and not patient.barcode_number:
                                patient.barcode_number = format_patient_barcode(patient.id)
                            await self.db.flush()
                        row_ok = True
                        break
                    except IntegrityError as exc:
                        if self._is_patient_code_duplicate_error(exc) and attempt < 4:
                            continue
                        row_err = str(exc)
                        break
                    except Exception as exc:
                        row_err = str(exc)
                        break
                if row_ok:
                    batch_created += 1
                else:
                    batch_failed += 1
                    if len(errors) < self._BULK_MAX_STORED_ERRORS:
                        errors.append({"row": row_idx, "error": row_err or "Failed to insert row"})
            return batch_created, batch_failed

    async def process_bulk_upload_job(self, job_id: str) -> dict:
        """Execute a queued PatientBulkUploadJob in chunked commits with live progress updates."""
        import logging
        import openpyxl
        from pydantic import ValidationError
        from sqlalchemy import select, update
        from app.utils.helpers import utc_now

        log = logging.getLogger(__name__)
        now = utc_now()

        # Atomically claim QUEUED job so redelivered Celery messages never double-import.
        claim_res = await self.db.execute(
            update(PatientBulkUploadJob)
            .where(PatientBulkUploadJob.job_id == job_id, PatientBulkUploadJob.status == "QUEUED")
            .values(status="PROCESSING", started_at=now)
        )
        if not claim_res.rowcount:
            await self.db.rollback()
            existing = (
                await self.db.execute(
                    select(PatientBulkUploadJob).where(PatientBulkUploadJob.job_id == job_id)
                )
            ).scalar_one_or_none()
            return {
                "job_id": job_id,
                "status": existing.status if existing else "NOT_FOUND",
                "skipped": True,
            }
        await self.db.commit()

        job = (
            await self.db.execute(
                select(PatientBulkUploadJob).where(PatientBulkUploadJob.job_id == job_id)
            )
        ).scalar_one()
        file_path = job.file_path
        hospital_id = job.hospital_id
        uploaded_by = job.uploaded_by
        errors: list[dict] = []
        total_rows = 0
        processed_rows = 0
        created_count = 0
        failed_count = 0
        wb = None

        try:
            # Check hospital subscription & patient limit ONCE instead of per row.
            remaining_quota: int | None = None
            if hospital_id is not None:
                from app.services.subscription_service import SubscriptionService

                sub_service = SubscriptionService(self.db)
                await sub_service.enforce_patient_limit(hospital_id)
                state = await sub_service.resolve_valid_subscription_state(hospital_id, bypass_cache=True)
                max_patients = state.get("max_patients")
                if max_patients is not None and int(max_patients) > 0:
                    current_count = await sub_service.repo.count_active_patients(hospital_id)
                    remaining_quota = max(0, int(max_patients) - int(current_count))

            wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
            ws = wb.active
            rows_iter = ws.iter_rows(values_only=True)
            header_row = next(rows_iter, None)
            headers = self._extract_and_validate_bulk_headers(header_row)

            batch_items: list[tuple[int, PatientCreate]] = []
            batch_parse_failed = 0

            async def _commit_progress_and_batch():
                nonlocal created_count, failed_count, processed_rows, remaining_quota, batch_parse_failed
                c_ok = 0
                c_fail = 0
                if batch_items:
                    c_ok, c_fail = await self._flush_bulk_patient_batch(batch_items, hospital_id, errors)
                    created_count += c_ok
                    failed_count += c_fail
                    if remaining_quota is not None:
                        remaining_quota = max(0, remaining_quota - c_ok)
                batch_processed = len(batch_items) + batch_parse_failed
                processed_rows += batch_processed
                batch_items.clear()
                batch_parse_failed = 0

                await self.db.execute(
                    update(PatientBulkUploadJob)
                    .where(PatientBulkUploadJob.job_id == job_id)
                    .values(
                        total_rows=max(job.total_rows or 0, total_rows),
                        processed_rows=processed_rows,
                        created_count=created_count,
                        failed_count=failed_count,
                        errors_json=list(errors),
                    )
                )
                await self.db.commit()

            for row_idx, row in enumerate(rows_iter, start=2):
                if all(cell is None for cell in row):
                    continue
                total_rows += 1

                if remaining_quota is not None and (remaining_quota - len(batch_items)) <= 0:
                    failed_count += 1
                    batch_parse_failed += 1
                    if len(errors) < self._BULK_MAX_STORED_ERRORS:
                        errors.append({
                            "row": row_idx,
                            "error": "Patient limit reached for your hospital's current subscription plan.",
                        })
                else:
                    try:
                        patient_create = self._parse_bulk_patient_row(headers, row, hospital_id)
                        batch_items.append((row_idx, patient_create))
                    except ValidationError as exc:
                        failed_count += 1
                        batch_parse_failed += 1
                        if len(errors) < self._BULK_MAX_STORED_ERRORS:
                            err_msg = "; ".join(
                                f"{'.'.join(str(loc) for loc in e['loc'])}: {e['msg']}" for e in exc.errors()
                            )
                            errors.append({"row": row_idx, "error": err_msg})
                    except BadRequestException as exc:
                        failed_count += 1
                        batch_parse_failed += 1
                        if len(errors) < self._BULK_MAX_STORED_ERRORS:
                            errors.append({"row": row_idx, "error": str(exc.detail)})
                    except Exception as exc:
                        failed_count += 1
                        batch_parse_failed += 1
                        if len(errors) < self._BULK_MAX_STORED_ERRORS:
                            errors.append({"row": row_idx, "error": str(exc)})

                if (len(batch_items) + batch_parse_failed) >= self._BULK_BATCH_SIZE:
                    await _commit_progress_and_batch()

            if batch_items or batch_parse_failed:
                await _commit_progress_and_batch()

            await self.audit_repo.create(
                "bulk_create",
                "patients",
                user_id=uploaded_by,
                resource_id=job_id,
                details=f"Bulk upload {job_id}: {created_count}/{total_rows} created, {failed_count} failed",
                hospital_id=hospital_id,
            )
            await self.db.execute(
                update(PatientBulkUploadJob)
                .where(PatientBulkUploadJob.job_id == job_id)
                .values(
                    status="COMPLETED",
                    total_rows=total_rows,
                    processed_rows=processed_rows,
                    created_count=created_count,
                    failed_count=failed_count,
                    errors_json=list(errors),
                    completed_at=utc_now(),
                )
            )
            await self.db.commit()
            return {
                "job_id": job_id,
                "status": "COMPLETED",
                "total_rows": total_rows,
                "created": created_count,
                "failed": failed_count,
            }
        except Exception as exc:
            await self.db.rollback()
            err_detail = getattr(exc, "detail", None) or str(exc)
            log.error("Bulk upload job %s failed: %s", job_id, err_detail, exc_info=True)
            await self.db.execute(
                update(PatientBulkUploadJob)
                .where(PatientBulkUploadJob.job_id == job_id)
                .values(
                    status="FAILED",
                    error_message=str(err_detail),
                    processed_rows=processed_rows,
                    created_count=created_count,
                    failed_count=failed_count,
                    errors_json=list(errors),
                    completed_at=utc_now(),
                )
            )
            await self.db.commit()
            return {
                "job_id": job_id,
                "status": "FAILED",
                "error_message": str(err_detail),
            }
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass
            self._safe_remove_file(file_path)

    async def import_patients_from_excel(
        self,
        file,
        user_id: int,
        current_user = None,
        hospital_id: int | None = None,
    ) -> dict:
        from io import BytesIO
        from pydantic import ValidationError
        import openpyxl
        from app.core.constants import UserRole

        role_name = current_user.role.name if (current_user and current_user.role) else ""
        if role_name != UserRole.SUPER_ADMIN and current_user is not None:
            hospital_id = self._resolve_tenant_hospital_id(current_user)
        else:
            if hospital_id is None and current_user is not None:
                hospital_id = self._resolve_tenant_hospital_id(current_user)

        contents = await file.read()
        wb = openpyxl.load_workbook(BytesIO(contents))
        ws = wb.active

        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        headers = self._extract_and_validate_bulk_headers(header_row)

        total_rows = 0
        created = 0
        failed = 0
        errors = []
        
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if all(cell is None for cell in row):
                continue
                
            total_rows += 1
            try:
                patient_create = self._parse_bulk_patient_row(headers, row, hospital_id)

                sp = self._begin_savepoint()
                if sp is not None:
                    async with sp:
                        await self.create(
                            patient_create,
                            user_id,
                            current_user=current_user,
                            hospital_id=hospital_id,
                            allow_duplicate_phone=True,
                        )
                else:
                    await self.create(
                        patient_create,
                        user_id,
                        current_user=current_user,
                        hospital_id=hospital_id,
                        allow_duplicate_phone=True,
                    )
                created += 1
                
            except ValidationError as e:
                failed += 1
                err_msg = "; ".join([f"{'.'.join(str(loc) for loc in error['loc'])}: {error['msg']}" for error in e.errors()])
                errors.append({
                    "row": row_idx,
                    "error": err_msg
                })
            except ConflictException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except NotFoundException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except BadRequestException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except Exception as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e)
                })
                
        await self.db.flush()
        return {
            "total_rows": total_rows,
            "created": created,
            "failed": failed,
            "errors": errors
        }

    async def export_patients(
        self,
        format_type: str,
        status: str | None = None,
        current_user = None,
        hospital_id: int | None = None,
    ):
        from io import BytesIO
        from datetime import datetime, date
        import os
        from app.core.constants import UserRole

        role_name = ""
        if current_user:
            role = getattr(current_user, "role", None)
            if hasattr(role, "name"):
                role_name = str(role.name).lower()
            elif isinstance(role, str):
                role_name = role.lower()

        if role_name == "patient":
            raise ForbiddenException("Patients are not authorized to export patient records")

        raw_role_name = (
            current_user.role.name
            if (current_user and current_user.role and hasattr(current_user.role, "name"))
            else role_name
        )
        role_norm = str(raw_role_name or "").strip().lower().replace("_", " ")
        is_super_admin = role_norm == UserRole.SUPER_ADMIN.lower()
        if not is_super_admin and current_user is not None:
            hospital_id = self._resolve_tenant_hospital_id(current_user)
            if hospital_id is None:
                raise ForbiddenException("Hospital context is required to export patients")
        else:
            if hospital_id is None and current_user is not None:
                hospital_id = self._resolve_tenant_hospital_id(current_user)

        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell

        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)
        hospital_name = branding.hospital_name
        hospital_address = branding.hospital_address
        hospital_phone = branding.hospital_phone
        hospital_email = branding.hospital_email
        hospital_logo = branding.logo_path

        format_full_address = self._format_full_address
        format_emergency_contact = self._format_emergency_contact

        from app.utils.helpers import format_datetime_ist_12h, utc_now

        def format_datetime_ist(dt) -> str:
            return format_datetime_ist_12h(dt, assume_utc_if_naive=True, empty="")

        nurse_id = None
        if current_user and current_user.role and current_user.role.name.lower() == "nurse":
            from app.models.nurse_model import Nurse
            from sqlalchemy import select
            res = await self.db.execute(select(Nurse.id).where(Nurse.user_id == current_user.id))
            nurse_id = res.scalar_one_or_none()
            if nurse_id is None:
                patients = []
            else:
                if status:
                    patients = await self.repo.filter_patients(status=status, limit=None, nurse_id=nurse_id, hospital_id=hospital_id)
                else:
                    patients = await self.repo.list_all(limit=None, nurse_id=nurse_id, hospital_id=hospital_id)
        else:
            allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
            if allowed_patient_ids is not None and len(allowed_patient_ids) == 0:
                patients = []
            else:
                if status:
                    patients = await self.repo.filter_patients(
                        status=status,
                        limit=None,
                        allowed_patient_ids=allowed_patient_ids,
                        hospital_id=hospital_id,
                    )
                else:
                    patients = await self.repo.list_all(
                        limit=None,
                        allowed_patient_ids=allowed_patient_ids,
                        hospital_id=hospital_id,
                    )

        if format_type == "excel":
            import base64
            import openpyxl
            from openpyxl.styles import Alignment, Font, PatternFill
            from openpyxl.utils import get_column_letter

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Patients Export"

            # Resolve hospital logo (50 mm width at 96 DPI ≈ 189 px, preserving aspect ratio)
            logo_img = None
            try:
                from openpyxl.drawing.image import Image as XLImage

                logo_source = None
                raw_data_uri = getattr(branding, "logo_data_uri", None)
                if hospital_logo and os.path.exists(hospital_logo):
                    logo_source = hospital_logo
                elif raw_data_uri and "," in raw_data_uri:
                    b64_part = raw_data_uri.split(",", 1)[1].strip()
                    logo_source = BytesIO(base64.b64decode(b64_part))

                if logo_source is not None:
                    logo_img = XLImage(logo_source)
                    target_w_px = round(50 * 96 / 25.4)  # 50 mm -> ~189 px
                    orig_w = getattr(logo_img, "width", 0) or 0
                    orig_h = getattr(logo_img, "height", 0) or 0
                    if orig_w > 0 and orig_h > 0:
                        scale = target_w_px / orig_w
                        logo_img.width = target_w_px
                        logo_img.height = max(1, int(round(orig_h * scale)))
                    else:
                        logo_img.width = target_w_px
                        logo_img.height = 60
                    ws.add_image(logo_img, "A1")
            except Exception:
                logo_img = None

            # Set row dimensions for header area; expand if needed so logo never overlaps Row 5
            r1_h, r2_h, r3_h, r4_h = 26.0, 22.0, 20.0, 12.0
            if logo_img is not None:
                needed_pt = (logo_img.height * 72.0 / 96.0) + 6.0
                current_pt = r1_h + r2_h + r3_h
                if needed_pt > current_pt:
                    r4_h = max(r4_h, round(needed_pt - current_pt + 6.0, 1))
            ws.row_dimensions[1].height = r1_h
            ws.row_dimensions[2].height = r2_h
            ws.row_dimensions[3].height = r3_h
            ws.row_dimensions[4].height = r4_h

            text_start_col = 3 if logo_img is not None else 1
            text_start_letter = get_column_letter(text_start_col)

            # Row 1: Hospital Name
            c1 = ws.cell(row=1, column=text_start_col, value=sanitize_excel_cell(hospital_name or "NexaCare Hospital"))
            c1.font = Font(size=14, bold=True, color="2563EB")
            c1.alignment = Alignment(horizontal="left", vertical="center")

            # Row 2: Hospital Address + Phone + Email + Website
            hospital_website = getattr(branding, "hospital_website", None)
            sub_info = []
            if hospital_address:
                sub_info.append(hospital_address)
            if hospital_phone:
                sub_info.append(f"Phone: {hospital_phone}")
            if hospital_email:
                sub_info.append(f"Email: {hospital_email}")
            if hospital_website:
                sub_info.append(f"Web: {hospital_website}")
            c2 = ws.cell(row=2, column=text_start_col, value=sanitize_excel_cell(" | ".join(sub_info) if sub_info else "Patient Management System"))
            c2.font = Font(size=9, italic=True, color="475569")
            c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

            # Row 3: Export Title + Generated Date + Total Records
            gen_time = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
            c3 = ws.cell(
                row=3,
                column=text_start_col,
                value=sanitize_excel_cell(f"PATIENTS REPORT  |  Generated At: {gen_time}  |  Total Records: {len(patients)}"),
            )
            c3.font = Font(size=10, bold=True, color="1E293B")
            c3.alignment = Alignment(horizontal="left", vertical="center")

            # Merge header text across C-P (or A-P when no logo) so text aligns cleanly to the right of the 50mm logo
            ws.merge_cells(f"{text_start_letter}1:P1")
            ws.merge_cells(f"{text_start_letter}2:P2")
            ws.merge_cells(f"{text_start_letter}3:P3")

            # Row 4: Blank spacing

            # Row 5: Table Headers
            headers = [
                "Sr. No.", "Patient Code", "Full Name", "Gender", "DOB", 
                "Blood Group", "Weight (kg)", "Blood Pressure", "Phone", "Email", "Full Address", 
                "Emergency Contact", "Diagnosis", "Created At",
                "Personal History", "Family History",
            ]

            header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True, size=10)
            header_align = Alignment(horizontal="left", vertical="center", wrap_text=True)

            for col_idx, header in enumerate(headers, start=1):
                cell = ws.cell(row=5, column=col_idx, value=header)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = header_align

            ws.row_dimensions[5].height = 24

            # Data rows start at row 6 (reuse Alignment instances & track column widths in one pass)
            center_top_align = Alignment(horizontal="center", vertical="top")
            left_top_wrap_align = Alignment(horizontal="left", vertical="top", wrap_text=True)
            col_max_lens = [len(h) for h in headers]

            for sr_no, p in enumerate(patients, start=1):
                row_idx = sr_no + 5
                row = [
                    sr_no,
                    p.patient_code,
                    f"{p.first_name} {p.last_name}".strip(),
                    p.gender or "",
                    str(p.dob) if p.dob else "",
                    p.blood_group or "",
                    p.weight if p.weight is not None else "",
                    p.blood_pressure or "",
                    p.phone or "",
                    p.email or "",
                    format_full_address(p.address, p.city, p.state, p.pincode),
                    format_emergency_contact(p.emergency_contact_name, p.emergency_contact_number, "\n"),
                    p.diagnosis or "",
                    format_datetime_ist(p.created_at),
                    getattr(p, "personal_history", None) or "",
                    getattr(p, "family_history", None) or "",
                ]
                for col_idx, val in enumerate(row, start=1):
                    sanitized = sanitize_excel_cell(val)
                    cell = ws.cell(row=row_idx, column=col_idx, value=sanitized)
                    cell.alignment = center_top_align if col_idx in (1, 4, 6, 7, 8) else left_top_wrap_align
                    val_str = str(sanitized) if sanitized is not None else ""
                    if val_str:
                        if "\n" in val_str:
                            cur_len = max(len(line) for line in val_str.split("\n"))
                        else:
                            cur_len = len(val_str)
                        if cur_len > col_max_lens[col_idx - 1]:
                            col_max_lens[col_idx - 1] = cur_len

            # Freeze panes at A6 and enable auto-filter on Row 5 table headers
            ws.freeze_panes = "A6"
            ws.auto_filter.ref = f"A5:P{len(patients) + 5}"

            # Apply auto-fit column widths computed during write pass
            for col_idx, max_len in enumerate(col_max_lens, start=1):
                col_letter = get_column_letter(col_idx)
                ws.column_dimensions[col_letter].width = max(max_len + 3, 12)
            if logo_img is not None:
                # Ensure Columns A+B together are at least ~200 px wide so 50mm (~189px) logo never overlaps Column C text
                ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 12, 12)
                ws.column_dimensions["B"].width = max(ws.column_dimensions["B"].width or 12, 18)
            ws.column_dimensions["J"].width = 25  # Email
            ws.column_dimensions["K"].width = 30  # Full Address
            ws.column_dimensions["L"].width = 22  # Emergency Contact
            ws.column_dimensions["M"].width = 20  # Diagnosis

            # Configure print footer
            h_name = hospital_name or "NexaCare Hospital"
            ws.oddFooter.center.text = f"{h_name} - Patients Report | Page &P of &N"

            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        elif format_type == "pdf":
            from fastapi.concurrency import run_in_threadpool

            generated_at = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
            rows_data = [
                (
                    str(sr_no),
                    p.patient_code or "-",
                    f"{p.first_name or ''} {p.last_name or ''}".strip() or "-",
                    p.gender or "-",
                    str(p.dob) if p.dob else "-",
                    p.blood_group or "-",
                    str(p.weight) if p.weight is not None else "-",
                    p.blood_pressure or "-",
                    p.phone or "-",
                    p.email or "-",
                    format_full_address(p.address, p.city, p.state, p.pincode),
                    format_emergency_contact(p.emergency_contact_name, p.emergency_contact_number, "\n"),
                    p.diagnosis or "-",
                    format_datetime_ist(p.created_at) or "-",
                )
                for sr_no, p in enumerate(patients, start=1)
            ]
            pdf_data = await run_in_threadpool(
                self._render_patients_export_pdf,
                rows_data=rows_data,
                generated_at=generated_at,
                hospital_name=hospital_name,
                hospital_address=hospital_address,
                hospital_phone=hospital_phone,
                hospital_email=hospital_email,
                hospital_website=branding.hospital_website,
                hospital_logo_path=hospital_logo,
                logo_data_uri=branding.logo_data_uri,
                is_nabh_accredited=branding.is_nabh_accredited,
                accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
            )
            return pdf_data, "application/pdf"

    @staticmethod
    def _render_patients_export_pdf(
        *,
        rows_data: list[tuple[str, ...]],
        generated_at: str,
        hospital_name: str | None,
        hospital_address: str | None,
        hospital_phone: str | None,
        hospital_email: str | None,
        hospital_website: str | None,
        hospital_logo_path: str | None,
        logo_data_uri: str | None,
        is_nabh_accredited: bool,
        accreditation_logo_data_uri: str | None,
    ) -> bytes:
        """Render large patient lists (10k+ rows) directly with ReportLab canvas to avoid Chromium OOM/502."""
        import base64
        import os
        from io import BytesIO
        from pathlib import Path
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.units import mm
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen import canvas as rl_canvas

        page_w, page_h = landscape(A4)
        margin_x = 9 * mm
        margin_top = 10 * mm
        margin_bottom = 13 * mm
        content_w = page_w - 2 * margin_x

        font_dir = Path(__file__).resolve().parent.parent / "static" / "fonts"
        registered_fonts = set(pdfmetrics.getRegisteredFontNames())
        body_font = "Helvetica"
        bold_font = "Helvetica-Bold"
        devanagari_font = None

        dejavu_path = font_dir / "DejaVuSans.ttf"
        if dejavu_path.is_file():
            if "DejaVuSans" not in registered_fonts:
                try:
                    pdfmetrics.registerFont(TTFont("DejaVuSans", str(dejavu_path)))
                    registered_fonts.add("DejaVuSans")
                except Exception:
                    pass
            if "DejaVuSans" in registered_fonts:
                body_font = "DejaVuSans"

        noto_path = font_dir / "NotoSansDevanagari-Regular.ttf"
        if noto_path.is_file():
            if "NotoSansDevanagari" not in registered_fonts:
                try:
                    pdfmetrics.registerFont(TTFont("NotoSansDevanagari", str(noto_path)))
                    registered_fonts.add("NotoSansDevanagari")
                except Exception:
                    pass
            if "NotoSansDevanagari" in registered_fonts:
                devanagari_font = "NotoSansDevanagari"

        # 14 columns matching patients_export_template.html widths (%)
        col_specs = [
            ("Sr.", 0.035, "center"),
            ("Patient Code", 0.115, "left"),
            ("Full Name", 0.095, "left"),
            ("Gender", 0.045, "center"),
            ("DOB", 0.060, "left"),
            ("Blood", 0.035, "center"),
            ("Wt", 0.035, "center"),
            ("BP", 0.045, "left"),
            ("Phone", 0.080, "left"),
            ("Email", 0.115, "left"),
            ("Full Address", 0.115, "left"),
            ("Emergency Contact", 0.095, "left"),
            ("Diagnosis", 0.065, "left"),
            ("Created At", 0.065, "left"),
        ]
        col_widths = [content_w * frac for _, frac, _ in col_specs]
        col_xs = [margin_x]
        for w in col_widths[:-1]:
            col_xs.append(col_xs[-1] + w)

        font_size = 6.2
        header_font_size = 6.4
        line_h = 7.6
        pad_x = 2.5
        pad_y = 2.2
        table_header_h = 15.0

        str_width = pdfmetrics.stringWidth
        width_cache: dict[tuple[str, str], float] = {}

        def _pick_font(text: str, is_header: bool = False) -> str:
            if is_header:
                return bold_font if not any("\u0900" <= ch <= "\u097f" for ch in text) else (devanagari_font or body_font)
            if devanagari_font and any("\u0900" <= ch <= "\u097f" for ch in text):
                return devanagari_font
            return body_font

        def _measure(text: str, f_name: str, f_size: float) -> float:
            if f_size == font_size:
                key = (text, f_name)
                cached = width_cache.get(key)
                if cached is None:
                    cached = str_width(text, f_name, f_size)
                    if len(width_cache) < 20000:
                        width_cache[key] = cached
                return cached
            return str_width(text, f_name, f_size)

        def _wrap_cell(text: str, max_w: float, f_name: str, max_lines: int = 3) -> list[str]:
            if not text:
                return ["-"]
            lines: list[str] = []
            for para in text.split("\n"):
                para = para.strip()
                if not para:
                    continue
                if _measure(para, f_name, font_size) <= max_w:
                    lines.append(para)
                else:
                    words = para.split()
                    cur = ""
                    for word in words:
                        cand = f"{cur} {word}".strip()
                        if _measure(cand, f_name, font_size) <= max_w:
                            cur = cand
                        else:
                            if cur:
                                lines.append(cur)
                                if len(lines) >= max_lines:
                                    break
                            # Hard-slice very long unbroken tokens (emails/codes)
                            while _measure(word, f_name, font_size) > max_w and len(word) > 1:
                                approx = max(1, int(len(word) * max_w / max(_measure(word, f_name, font_size), 1.0)))
                                while approx > 1 and _measure(word[:approx], f_name, font_size) > max_w:
                                    approx -= 1
                                lines.append(word[:approx])
                                word = word[approx:]
                                if len(lines) >= max_lines:
                                    break
                            cur = word
                        if len(lines) >= max_lines:
                            break
                    if cur and len(lines) < max_lines:
                        lines.append(cur)
                if len(lines) >= max_lines:
                    break
            return lines or ["-"]

        def _load_image_reader(path: str | None, data_uri: str | None):
            try:
                if path and os.path.exists(path):
                    return ImageReader(path)
                if data_uri and "," in data_uri:
                    b64_part = data_uri.split(",", 1)[1].strip()
                    return ImageReader(BytesIO(base64.b64decode(b64_part)))
            except Exception:
                return None
            return None

        logo_reader = _load_image_reader(hospital_logo_path, logo_data_uri)
        nabh_reader = _load_image_reader(None, accreditation_logo_data_uri) if is_nabh_accredited else None

        buf = BytesIO()
        c = rl_canvas.Canvas(buf, pagesize=landscape(A4), pageCompression=1)
        h_name = hospital_name or "NexaCare Hospital"
        total_records = len(rows_data)
        c.setTitle(f"{h_name} - Patients Report")

        # Colors matching HTML template
        blue_brand = colors.HexColor("#1e40af")
        blue_line = colors.HexColor("#2563eb")
        slate_sub = colors.HexColor("#475569")
        slate_muted = colors.HexColor("#64748b")
        border_col = colors.HexColor("#cbd5e1")
        header_border = colors.HexColor("#222222")
        zebra_col = colors.HexColor("#f8fafc")
        dark_text = colors.HexColor("#111111")

        page_num = 1

        def _draw_first_page_header() -> float:
            top_y = page_h - margin_top
            header_bottom_y = top_y - 42
            x_text = margin_x

            if logo_reader is not None:
                try:
                    iw, ih = logo_reader.getSize()
                    target_w = min(46 * mm, 130)
                    target_h = (ih / iw) * target_w if iw > 0 else 36
                    if target_h > 38:
                        target_w = target_w * (38 / target_h)
                        target_h = 38
                    c.drawImage(logo_reader, margin_x, top_y - target_h, width=target_w, height=target_h, mask="auto")
                    c.setStrokeColor(border_col)
                    c.setLineWidth(0.7)
                    c.line(margin_x + target_w + 6, top_y, margin_x + target_w + 6, header_bottom_y + 4)
                    x_text = margin_x + target_w + 12
                except Exception:
                    x_text = margin_x

            c.setFillColor(blue_brand)
            c.setFont(bold_font, 13)
            c.drawString(x_text, top_y - 13, h_name[:70])

            sub_y = top_y - 24
            c.setFillColor(slate_sub)
            c.setFont(body_font, 7.5)
            if hospital_address:
                c.drawString(x_text, sub_y, hospital_address[:95])
                sub_y -= 9
            contact_parts = []
            if hospital_phone:
                contact_parts.append(f"Phone: {hospital_phone}")
            if hospital_email:
                contact_parts.append(f"Email: {hospital_email}")
            if hospital_website:
                contact_parts.append(f"Web: {hospital_website}")
            if contact_parts:
                c.drawString(x_text, sub_y, " • ".join(contact_parts)[:105])

            right_edge = page_w - margin_x
            if nabh_reader is not None:
                try:
                    iw, ih = nabh_reader.getSize()
                    nw = min(56, (iw / ih) * 34 if ih > 0 else 34)
                    nh = min(34, (ih / iw) * nw if iw > 0 else 34)
                    c.drawImage(nabh_reader, right_edge - nw, top_y - nh - 2, width=nw, height=nh, mask="auto")
                    right_edge -= nw + 8
                except Exception:
                    pass

            c.setFillColor(dark_text)
            c.setFont(bold_font, 12)
            c.drawRightString(right_edge, top_y - 14, "PATIENTS REPORT")
            c.setFillColor(slate_sub)
            c.setFont(body_font, 7.5)
            c.drawRightString(right_edge, top_y - 26, f"Total Records: {total_records}  |  Generated At: {generated_at}")

            c.setStrokeColor(blue_line)
            c.setLineWidth(1.4)
            c.line(margin_x, header_bottom_y, page_w - margin_x, header_bottom_y)
            return header_bottom_y - 6

        def _draw_table_header(y_top: float) -> float:
            y_bot = y_top - table_header_h
            c.setFillColor(colors.white)
            c.rect(margin_x, y_bot, content_w, table_header_h, fill=1, stroke=0)
            c.setStrokeColor(border_col)
            c.setLineWidth(0.45)
            c.rect(margin_x, y_bot, content_w, table_header_h, fill=0, stroke=1)
            c.setFillColor(colors.black)
            c.setFont(bold_font, header_font_size)
            for idx, (label, _, align) in enumerate(col_specs):
                x0 = col_xs[idx]
                w = col_widths[idx]
                if idx > 0:
                    c.setStrokeColor(border_col)
                    c.line(x0, y_bot, x0, y_top)
                ty = y_bot + (table_header_h - header_font_size) / 2.0 + 1.0
                if align == "center":
                    c.drawCentredString(x0 + w / 2.0, ty, label)
                else:
                    c.drawString(x0 + pad_x, ty, label)
            c.setStrokeColor(header_border)
            c.setLineWidth(1.0)
            c.line(margin_x, y_bot, page_w - margin_x, y_bot)
            return y_bot

        def _draw_page_footer(p_no: int) -> None:
            c.setFillColor(slate_sub)
            c.setFont(body_font, 7.5)
            c.drawCentredString(page_w / 2.0, 6 * mm, f"Page {p_no}")

        y = _draw_first_page_header()
        y = _draw_table_header(y)
        _draw_page_footer(page_num)

        for row_idx, row_vals in enumerate(rows_data):
            wrapped_cols: list[tuple[list[str], str]] = []
            max_lines = 1
            for col_idx, val in enumerate(row_vals):
                f_name = _pick_font(val)
                cell_w = col_widths[col_idx] - 2 * pad_x
                # Created At splits date and time on two lines
                if col_idx == 13 and val and val != "-" and " " in val:
                    d_part, t_part = val.split(" ", 1)
                    lines = [d_part, t_part]
                else:
                    lines = _wrap_cell(val, cell_w, f_name, max_lines=3)
                wrapped_cols.append((lines, f_name))
                if len(lines) > max_lines:
                    max_lines = len(lines)

            row_h = max_lines * line_h + 2 * pad_y
            if y - row_h < margin_bottom:
                c.showPage()
                page_num += 1
                y = _draw_table_header(page_h - margin_top)
                _draw_page_footer(page_num)

            y_bot = y - row_h
            if row_idx % 2 == 1:
                c.setFillColor(zebra_col)
                c.rect(margin_x, y_bot, content_w, row_h, fill=1, stroke=0)

            c.setStrokeColor(border_col)
            c.setLineWidth(0.35)
            c.rect(margin_x, y_bot, content_w, row_h, fill=0, stroke=1)

            c.setFillColor(dark_text)
            for col_idx, (lines, f_name) in enumerate(wrapped_cols):
                x0 = col_xs[col_idx]
                w = col_widths[col_idx]
                align = col_specs[col_idx][2]
                if col_idx > 0:
                    c.line(x0, y_bot, x0, y)
                c.setFont(f_name, font_size)
                ty = y - pad_y - font_size
                for line in lines:
                    if align == "center":
                        c.drawCentredString(x0 + w / 2.0, ty, line)
                    else:
                        c.drawString(x0 + pad_x, ty, line)
                    ty -= line_h

            y = y_bot

        # Footer block after last row
        footer_h = 34
        if y - footer_h - 8 < margin_bottom:
            c.showPage()
            page_num += 1
            y = page_h - margin_top
            _draw_page_footer(page_num)

        fy = y - 10
        c.setStrokeColor(border_col)
        c.setLineWidth(1.0)
        c.line(margin_x, fy, page_w - margin_x, fy)
        c.setFillColor(dark_text)
        c.setFont(bold_font, 7.5)
        c.drawCentredString(page_w / 2.0, fy - 11, f"{h_name} - Patient Management Export")
        c.setFillColor(slate_muted)
        c.setFont(body_font, 6.8)
        c.drawCentredString(
            page_w / 2.0,
            fy - 20,
            "This is an official computer-generated report and does not require a physical signature.",
        )
        if hospital_phone or hospital_email:
            parts = []
            if hospital_phone:
                parts.append(f"Phone: {hospital_phone}")
            if hospital_email:
                parts.append(f"Email: {hospital_email}")
            c.setFillColor(slate_sub)
            c.drawCentredString(page_w / 2.0, fy - 29, "For inquiries: " + " | ".join(parts))

        c.save()
        return buf.getvalue()

    @staticmethod
    def _clean_display_text(value: object, default: str = "-") -> str:
        if value is None:
            return default
        text = str(value).strip()
        if not text or text.lower() in ("none", "null"):
            return default
        return text

    @staticmethod
    def _format_full_address(
        address: str | None, city: str | None, state: str | None, pincode: str | None
    ) -> str:
        parts = []
        for val in (address, city, state):
            if val and str(val).strip() and str(val).strip().lower() not in ("none", "null"):
                parts.append(str(val).strip())
        main_addr = ", ".join(parts)

        pincode_clean = None
        if pincode and str(pincode).strip() and str(pincode).strip().lower() not in ("none", "null"):
            pincode_clean = str(pincode).strip()

        if main_addr:
            return f"{main_addr} - {pincode_clean}" if pincode_clean else main_addr
        return pincode_clean if pincode_clean else "-"

    @staticmethod
    def _format_emergency_contact(
        name: str | None, phone: str | None, line_break: str = "\n"
    ) -> str:
        name_clean = (
            str(name).strip()
            if name and str(name).strip() and str(name).strip().lower() not in ("none", "null")
            else None
        )
        phone_clean = (
            str(phone).strip()
            if phone and str(phone).strip() and str(phone).strip().lower() not in ("none", "null")
            else None
        )
        if name_clean and phone_clean:
            return f"{name_clean}{line_break}{phone_clean}"
        if name_clean:
            return name_clean
        if phone_clean:
            return phone_clean
        return "-"

    @staticmethod
    def _compute_age(dob: date | None) -> int | None:
        if not dob:
            return None
        today = date.today()
        return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))

    @staticmethod
    def _is_authorized_for_mobile(current_user) -> bool:
        if not current_user or not getattr(current_user, "role", None):
            return False
        from app.core.constants import UserRole

        role_name = (getattr(current_user.role, "name", None) or "").strip()
        base_role = (getattr(current_user.role, "base_role_type", None) or "").strip()
        role_norm = role_name.lower().replace("_", " ")
        base_norm = base_role.lower().replace("_", " ")

        allowed = {
            UserRole.SUPER_ADMIN.lower(),
            UserRole.HOSPITAL_ADMIN.lower(),
            UserRole.DOCTOR.lower(),
            UserRole.NURSE.lower(),
            UserRole.RECEPTIONIST.lower(),
            UserRole.PATIENT.lower(),
        }
        return role_norm in allowed or base_norm in allowed

    async def get_by_barcode(
        self,
        barcode_number: str,
        current_user=None,
        hospital_id: int | None = None,
    ):
        from app.schemas.patient_schema import (
            PatientBarcodeAdmissionResponse,
            PatientBarcodeScanResponse,
        )
        from app.utils.barcode_utils import normalize_barcode

        normalized = normalize_barcode(barcode_number)
        resolved_hospital_id = self._resolve_tenant_hospital_id(current_user, hospital_id)

        patient = await self.repo.get_by_barcode(normalized, hospital_id=resolved_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")

        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient.id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        adm_ctx = await self.repo.get_barcode_admission_context(patient)
        adm_dict = adm_ctx.get("admission")
        adm_model = PatientBarcodeAdmissionResponse(**adm_dict) if adm_dict else None

        mobile = patient.phone if self._is_authorized_for_mobile(current_user) else None
        full_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip()

        await self.audit_repo.create(
            "barcode_scan",
            "patients",
            user_id=getattr(current_user, "id", None),
            resource_id=str(patient.id),
        )

        return PatientBarcodeScanResponse(
            patient_id=patient.id,
            patient_code=patient.patient_code,
            barcode_number=patient.barcode_number or normalized,
            patient_name=full_name,
            age=self._compute_age(patient.dob),
            gender=patient.gender,
            mobile_number=mobile,
            blood_group=patient.blood_group,
            hospital_id=patient.hospital_id,
            hospital_name=getattr(patient, "hospital_name", None),
            registration_date=patient.created_at,
            patient_status=patient.status,
            current_admission_status=adm_ctx["current_admission_status"],
            admission_id=adm_model.admission_id if adm_model else None,
            admission_number=adm_model.admission_number if adm_model else None,
            admission_date=adm_model.admission_date if adm_model else None,
            department=adm_model.department if adm_model else None,
            floor_name=adm_model.floor_name if adm_model else None,
            ward_name=adm_model.ward_name if adm_model else None,
            bed_number=adm_model.bed_number if adm_model else None,
            assigned_doctor=adm_model.assigned_doctor if adm_model else None,
            admission_status=adm_model.admission_status if adm_model else None,
            admission=adm_model,
        )

    async def scan_barcode(
        self,
        barcode: str | None,
        current_user=None,
        hospital_id: int | None = None,
    ):
        """Validate strict NXH barcode, enforce tenant/RBAC isolation, and return patient + bed details."""
        from app.schemas.patient_schema import PatientScanBarcodeResponse
        from app.utils.barcode_utils import validate_strict_nxh_barcode

        validated_barcode = validate_strict_nxh_barcode(barcode)
        resolved_hospital_id = self._resolve_tenant_hospital_id(current_user, hospital_id)

        patient = await self.repo.get_by_barcode(
            validated_barcode,
            hospital_id=resolved_hospital_id,
            exact=True,
        )
        if not patient:
            raise NotFoundException("Patient not found")

        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient.id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        adm_ctx = await self.repo.get_barcode_admission_context(patient)
        adm_dict = adm_ctx.get("admission")

        mobile = patient.phone if self._is_authorized_for_mobile(current_user) else None
        full_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip()

        await self.audit_repo.create(
            "barcode_scan",
            "patients",
            user_id=getattr(current_user, "id", None),
            resource_id=str(patient.id),
        )

        return PatientScanBarcodeResponse(
            patient_id=patient.id,
            patient_code=patient.patient_code,
            uhid=patient.patient_code,
            barcode_number=patient.barcode_number or validated_barcode,
            full_name=full_name,
            mobile=mobile,
            hospital_id=patient.hospital_id,
            status=patient.status,
            admission_status=str(adm_ctx["current_admission_status"]).lower(),
            department=adm_dict.get("department") if adm_dict else None,
            ward=adm_dict.get("ward_name") if adm_dict else None,
            floor=adm_dict.get("floor_name") if adm_dict else None,
            bed_number=adm_dict.get("bed_number") if adm_dict else None,
        )

    async def get_barcode_png(
        self,
        patient_id: int,
        current_user=None,
        hospital_id: int | None = None,
    ) -> tuple[bytes, str]:
        from app.utils.barcode_utils import assign_patient_barcode, generate_code128_png_bytes

        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient_id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        resolved_hospital_id = self._resolve_tenant_hospital_id(current_user, hospital_id)
        patient = await self.repo.get_by_id(patient_id, hospital_id=resolved_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")

        barcode_val = await assign_patient_barcode(self.db, patient)
        png_bytes = generate_code128_png_bytes(barcode_val)
        return png_bytes, barcode_val

    async def generate_patient_id_card_pdf(
        self,
        patient_id: int,
        current_user=None,
        hospital_id: int | None = None,
    ) -> tuple[bytes, str]:
        from jinja2 import Environment, FileSystemLoader
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.barcode_utils import assign_patient_barcode, generate_code128_data_uri
        from app.utils.pdf_generator import html_to_pdf

        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient_id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        resolved_hospital_id = self._resolve_tenant_hospital_id(current_user, hospital_id)
        patient = await self.repo.get_by_id(patient_id, hospital_id=resolved_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")

        barcode_val = await assign_patient_barcode(self.db, patient)
        barcode_data_uri = generate_code128_data_uri(barcode_val)

        target_branding_hospital_id = resolved_hospital_id or patient.hospital_id
        branding = await BrandingResolverService.resolve_branding(
            self.db, current_user, hospital_id=target_branding_hospital_id
        )

        age = self._compute_age(patient.dob)
        age_display = f"{age} yrs" if age is not None else "N/A"
        reg_date = patient.created_at.strftime("%Y-%m-%d") if patient.created_at else "N/A"
        patient_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip()

        from html import escape
        from jinja2 import TemplateNotFound
        from app.utils.helpers import format_datetime_ist_12h, utc_now

        downloaded_at = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
        hospital_name_val = branding.hospital_name or "NexaCare Hospital"
        gender_val = patient.gender or "N/A"
        blood_group_val = patient.blood_group or "N/A"

        env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        try:
            template = env.get_template("patient_id_card_template.html")
            html_content = template.render(
                hospital_name=hospital_name_val,
                hospital_contact=branding.contact_line,
                hospital_logo=branding.logo_data_uri,
                patient_name=patient_name,
                barcode_number=barcode_val,
                patient_code=patient.patient_code,
                age_display=age_display,
                gender_display=gender_val,
                blood_group_display=blood_group_val,
                registration_date_display=reg_date,
                barcode_data_uri=barcode_data_uri,
                downloaded_at=downloaded_at,
            )
        except TemplateNotFound:
            logo_html = (
                f'<img src="{escape(branding.logo_data_uri)}" alt="Logo" style="max-height:42px;max-width:110px;object-fit:contain;">'
                if branding.logo_data_uri
                else ""
            )
            barcode_html = (
                f'<img src="{escape(barcode_data_uri)}" alt="Barcode" style="max-height:48px;max-width:220px;">'
                if barcode_data_uri
                else ""
            )
            html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  @page {{ size: A5 landscape; margin: 14mm; }}
  body {{ font-family: Arial, Helvetica, sans-serif; color: #1e293b; margin: 0; font-size: 10pt; }}
  .card {{ border: 1.5px solid #1d4ed8; border-radius: 8px; padding: 14px 18px; }}
  .hdr {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #cbd5e1; padding-bottom: 8px; margin-bottom: 10px; }}
  .hosp {{ font-size: 13pt; font-weight: bold; color: #1e3a8a; }}
  .contact {{ font-size: 8.5pt; color: #475569; margin-top: 2px; }}
  table.meta {{ width: 100%; border-collapse: collapse; margin-bottom: 10px; }}
  table.meta td {{ padding: 4px 6px; vertical-align: top; }}
  .lbl {{ color: #64748b; font-size: 8.5pt; }}
  .val {{ font-weight: bold; color: #0f172a; }}
  .ftr {{ border-top: 1px solid #e2e8f0; padding-top: 8px; display: flex; justify-content: space-between; align-items: center; font-size: 8.5pt; color: #475569; }}
</style>
</head>
<body>
  <div class="card">
    <div class="hdr">
      <div>
        <div class="hosp">{escape(hospital_name_val)}</div>
        <div class="contact">{escape(branding.contact_line or "")}</div>
      </div>
      <div>{logo_html}</div>
    </div>
    <table class="meta">
      <tr>
        <td><span class="lbl">Patient Name:</span> <span class="val">{escape(patient_name or "N/A")}</span></td>
        <td><span class="lbl">Patient Code:</span> <span class="val">{escape(patient.patient_code or "N/A")}</span></td>
      </tr>
      <tr>
        <td><span class="lbl">Age / Gender:</span> <span class="val">{escape(age_display)} / {escape(gender_val)}</span></td>
        <td><span class="lbl">Blood Group:</span> <span class="val">{escape(blood_group_val)}</span></td>
      </tr>
      <tr>
        <td><span class="lbl">Registration Date:</span> <span class="val">{escape(reg_date)}</span></td>
        <td><span class="lbl">Barcode:</span> <span class="val">{escape(barcode_val or "")}</span></td>
      </tr>
    </table>
    <div style="text-align:center;margin:6px 0;">{barcode_html}</div>
    <div class="ftr">
      <span>Patient ID Card</span>
      <span>Downloaded At: {escape(downloaded_at)}</span>
    </div>
  </div>
</body>
</html>"""
        pdf_bytes = html_to_pdf(html_content)
        return pdf_bytes, barcode_val

    async def generate_patient_registration_pdf(
        self,
        patient_id: int,
        current_user=None,
        hospital_id: int | None = None,
    ) -> tuple[bytes, str]:
        import re
        from fastapi.concurrency import run_in_threadpool
        from jinja2 import Environment, FileSystemLoader
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.barcode_utils import (
            assign_patient_barcode,
            generate_code128_data_uri,
            generate_qr_data_uri,
        )
        from app.utils.helpers import format_datetime_ist_12h, utc_now
        from app.utils.pdf_generator import html_to_pdf

        allowed_patient_ids = await self._resolve_allowed_patient_ids(current_user)
        if allowed_patient_ids is not None and patient_id not in allowed_patient_ids:
            raise NotFoundException("Patient not found")

        resolved_hospital_id = self._resolve_tenant_hospital_id(current_user, hospital_id)
        patient = await self.repo.get_by_id(patient_id, hospital_id=resolved_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")

        barcode_val = await assign_patient_barcode(self.db, patient)
        barcode_data_uri = generate_code128_data_uri(barcode_val)

        patient_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip() or "N/A"
        qr_parts = [
            f"UHID:{patient.patient_code}" if patient.patient_code else "",
            f"ID:{patient.id}",
            f"BARCODE:{barcode_val}" if barcode_val else "",
            f"NAME:{patient_name}" if patient_name != "N/A" else "",
        ]
        qr_payload = "|".join(part for part in qr_parts if part)
        qr_data_uri = generate_qr_data_uri(qr_payload)

        target_branding_hospital_id = resolved_hospital_id or patient.hospital_id
        branding = await BrandingResolverService.resolve_branding(
            self.db, current_user, hospital_id=target_branding_hospital_id
        )

        age = self._compute_age(patient.dob)
        age_display = f"{age} yrs" if age is not None else "N/A"
        dob_display = patient.dob.strftime("%Y-%m-%d") if patient.dob else "-"
        reg_date_display = (
            format_datetime_ist_12h(patient.created_at, assume_utc_if_naive=True, empty="-")
            if patient.created_at
            else "-"
        )
        downloaded_at = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)

        referrer_obj = getattr(patient, "referrer", None)
        referred_by_name = getattr(referrer_obj, "name", None) if referrer_obj else None

        weight_display = f"{patient.weight:g} kg" if patient.weight is not None else "-"
        status_raw = self._clean_display_text(getattr(patient, "status", None), default="Active")
        status_display = status_raw.replace("_", " ").title() if status_raw != "-" else "Active"

        env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        template = env.get_template("patient_registration_pdf_template.html")
        html_content = template.render(
            hospital_name=branding.hospital_name or "NexaCare Hospital",
            hospital_contact=branding.contact_line,
            hospital_logo=branding.logo_data_uri,
            is_nabh_accredited=branding.is_nabh_accredited,
            accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
            patient_id=patient.id,
            patient_name=patient_name,
            patient_code=self._clean_display_text(patient.patient_code, default=f"ID-{patient.id}"),
            barcode_number=barcode_val,
            barcode_data_uri=barcode_data_uri,
            qr_data_uri=qr_data_uri,
            registration_date_display=reg_date_display,
            status_display=status_display,
            gender_display=self._clean_display_text(patient.gender),
            dob_display=dob_display,
            age_display=age_display,
            blood_group_display=self._clean_display_text(patient.blood_group),
            marital_status_display=self._clean_display_text(patient.marital_status),
            phone_display=self._clean_display_text(patient.phone),
            email_display=self._clean_display_text(patient.email),
            preferred_language_display=self._clean_display_text(patient.preferred_language),
            emergency_contact_display=self._format_emergency_contact(
                patient.emergency_contact_name,
                patient.emergency_contact_number,
                line_break=" | ",
            ),
            full_address_display=self._format_full_address(
                patient.address, patient.city, patient.state, patient.pincode
            ),
            diagnosis_display=self._clean_display_text(patient.diagnosis),
            weight_display=weight_display,
            blood_pressure_display=self._clean_display_text(patient.blood_pressure),
            allergies_display=self._clean_display_text(patient.allergies),
            chronic_disease_display=self._clean_display_text(patient.chronic_disease),
            medical_history_display=self._clean_display_text(patient.medical_history),
            personal_history_display=self._clean_display_text(patient.personal_history),
            family_history_display=self._clean_display_text(patient.family_history),
            insurance_provider_display=self._clean_display_text(patient.insurance_provider),
            insurance_number_display=self._clean_display_text(patient.insurance_number),
            referred_by_display=self._clean_display_text(referred_by_name),
            referral_notes_display=self._clean_display_text(patient.referral_notes),
            downloaded_at=downloaded_at,
        )

        pdf_bytes = await run_in_threadpool(html_to_pdf, html_content)
        await self.audit_repo.create(
            "download_pdf",
            "patients",
            user_id=getattr(current_user, "id", None),
            resource_id=str(patient.id),
            hospital_id=patient.hospital_id,
        )

        safe_code = re.sub(r"[^A-Za-z0-9._-]", "_", patient.patient_code or f"ID{patient.id}")
        filename = f"patient_{safe_code}_{patient.id}.pdf"
        return pdf_bytes, filename
