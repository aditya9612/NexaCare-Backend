from typing import Any, Optional

from fastapi import UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import UserRole
from app.core.exceptions import BadRequestException, ConflictException, ForbiddenException, NotFoundException
from app.core.security import get_password_hash
from app.models.doctor_model import Doctor, DoctorSchedule
from app.models.user_model import User
from app.repositories.audit_repository import AuditRepository
from app.repositories.auth_repository import AuthRepository
from app.repositories.department_repository import DepartmentRepository
from app.repositories.doctor_repository import DoctorRepository
from app.repositories.rbac_repository import RBACRepository
from app.schemas.appointment_schema import AppointmentResponse, DoctorAppointmentListResponse
from app.schemas.doctor_schema import (
    DoctorCreate,
    DoctorOnboardCreate,
    DoctorOnboardResponse,
    DoctorOnboardUserSummary,
    DoctorResponse,
    DoctorScheduleCreate,
    DoctorScheduleResponse,
    DoctorScheduleUpdate,
    DoctorUpdate,
)
from app.utils.helpers import format_datetime_ist_12h, generate_doctor_code, generate_user_code, utc_now
from app.utils.pagination import build_paginated_result


async def save_doctor_image(file: UploadFile) -> str:
    import os
    import uuid
    from pathlib import Path
    import aiofiles
    from fastapi import HTTPException, status
    from app.core.config import settings

    filename = file.filename or ""
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    if ext not in {"jpg", "jpeg", "png", "webp"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File type not allowed. Only jpg, jpeg, png, and webp are allowed."
        )

    upload_dir = Path("app/uploads/doctors")
    upload_dir.mkdir(parents=True, exist_ok=True)
    
    unique_filename = f"{uuid.uuid4().hex}.{ext}"
    filepath = upload_dir / unique_filename

    content = await file.read()
    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Image size exceeds maximum allowed limit of {settings.MAX_UPLOAD_SIZE_MB}MB"
        )

    async with aiofiles.open(filepath, "wb") as f:
        await f.write(content)

    return str(filepath).replace(os.sep, "/")


async def save_doctor_base64_image(base64_str: str) -> str:
    import base64
    import os
    import uuid
    from pathlib import Path
    import aiofiles
    from fastapi import HTTPException, status
    from app.core.config import settings

    if not base64_str:
        return ""

    header, _, encoded = base64_str.partition(",")
    if not encoded:
        encoded = header
        ext = "jpg"
    else:
        if "png" in header.lower():
            ext = "png"
        elif "webp" in header.lower():
            ext = "webp"
        elif "jpeg" in header.lower() or "jpg" in header.lower():
            ext = "jpeg"
        else:
            ext = "jpg"

    try:
        content = base64.b64decode(encoded)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid base64 image data"
        )

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Image size exceeds maximum allowed limit of {settings.MAX_UPLOAD_SIZE_MB}MB"
        )

    upload_dir = Path("app/uploads/doctors")
    upload_dir.mkdir(parents=True, exist_ok=True)

    unique_filename = f"{uuid.uuid4().hex}.{ext}"
    filepath = upload_dir / unique_filename

    async with aiofiles.open(filepath, "wb") as f:
        await f.write(content)

    return str(filepath).replace(os.sep, "/")



class DoctorService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = DoctorRepository(db)
        self.auth_repo = AuthRepository(db)
        self.rbac_repo = RBACRepository(db)
        self.audit_repo = AuditRepository(db)
        self.dept_repo = DepartmentRepository(db)

    def _raise_doctor_integrity_error(self, exc: IntegrityError) -> None:
        err_msg = str(exc.orig).lower()
        if "license_number" in err_msg:
            raise ConflictException("A doctor with this license number already exists") from exc
        if "duplicate" in err_msg and "user_id" in err_msg:
            raise ConflictException("This user already has a doctor profile") from exc
        if "doctors_ibfk" in err_msg or "foreign key" in err_msg:
            raise ConflictException("The specified user_id does not exist") from exc
        raise ConflictException("Doctor could not be saved due to a database conflict") from exc

    async def _validate_department(self, department_id: int | None, hospital_id: int | None = None) -> None:
        """Raise 404 if department_id is given but doesn't exist for this tenant."""
        if department_id is not None:
            dept = await self.dept_repo.get_by_id(department_id, hospital_id=hospital_id)
            if not dept:
                raise NotFoundException(f"Department with ID {department_id} not found")

    async def list_doctors(
        self,
        current_user: User,
        page: int | None = None,
        size: int | None = None,
        department_id: int | None = None,
        availability_status: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        hospital_id: int | None = None,
    ):
        from app.schemas.doctor_schema import DoctorPaginatedResult
        from app.core.dependencies import resolve_tenant_id
        import math

        from app.services.branding_resolver_service import BrandingResolverService

        if hospital_id is None and current_user is not None:
            role_name = current_user.role.name.lower() if current_user.role and current_user.role.name else ""
            if role_name not in ("super admin", "super_admin"):
                hospital_id = resolve_tenant_id(current_user)

        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)
        counts = await self.repo.get_doctor_counts(hospital_id=hospital_id)

        if current_user.role and current_user.role.name == UserRole.LAB_TECHNICIAN:
            from app.models.staff_model import Staff
            from sqlalchemy import select
            result = await self.db.execute(
                select(Staff).where(Staff.email == current_user.email, Staff.is_deleted == False)
            )
            staff = result.scalar_one_or_none()
            if not staff:
                raise NotFoundException("Lab technician profile not found")
            if staff.department_id is None:
                raise BadRequestException("Lab technician department is not assigned")
            department_id = staff.department_id

        if current_user.role and current_user.role.name == UserRole.DOCTOR:
            doctor = await self.repo.get_by_user_id(current_user.id)
            if not doctor:
                raise NotFoundException("Doctor profile not found")
            is_first_page = (page is None or page == 1)
            items = [DoctorResponse.model_validate(doctor)] if is_first_page else []
            return DoctorPaginatedResult(
                items=items,
                total=1,
                page=page if page is not None else 1,
                size=size if size is not None else 1,
                pages=1 if is_first_page else 0,
                total_doctors=counts["total_doctors"],
                available_doctors=counts["available_doctors"],
                on_leave_doctors=counts["on_leave_doctors"]
            )

        if page is None:
            # Unpaginated: return all matching records
            items = await self.repo.list_all(
                skip=None, limit=None, department_id=department_id,
                availability_status=availability_status, sort_by=sort_by, sort_order=sort_order,
                hospital_id=hospital_id,
            )
            total = await self.repo.count_all(
                department_id=department_id,
                availability_status=availability_status,
                hospital_id=hospital_id,
            )
            return DoctorPaginatedResult(
                items=[DoctorResponse.model_validate(d) for d in items],
                total=total,
                page=1,
                size=total,
                pages=1 if total > 0 else 0,
                total_doctors=counts["total_doctors"],
                available_doctors=counts["available_doctors"],
                on_leave_doctors=counts["on_leave_doctors"]
            )
        else:
            # Paginated
            effective_size = size if size is not None else 20
            skip = (page - 1) * effective_size
            items = await self.repo.list_all(
                skip=skip, limit=effective_size, department_id=department_id,
                availability_status=availability_status, sort_by=sort_by, sort_order=sort_order,
                hospital_id=hospital_id,
            )
            total = await self.repo.count_all(
                department_id=department_id,
                availability_status=availability_status,
                hospital_id=hospital_id,
            )
            pages = math.ceil(total / effective_size) if effective_size else 0
            return DoctorPaginatedResult(
                items=[DoctorResponse.model_validate(d) for d in items],
                total=total,
                page=page,
                size=effective_size,
                pages=pages,
                total_doctors=counts["total_doctors"],
                available_doctors=counts["available_doctors"],
                on_leave_doctors=counts["on_leave_doctors"]
            )

    async def get_by_id(self, doctor_id: int, current_user = None) -> DoctorResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        doctor = await self.repo.get_by_id(doctor_id, hospital_id=hospital_id)
        if not doctor:
            raise NotFoundException("Doctor not found")
        return DoctorResponse.model_validate(doctor)

    async def create(
        self,
        data: DoctorCreate,
        user_id: int,
        image_file: Optional[UploadFile] = None,
        hospital_id: Optional[int] = None,
    ) -> DoctorResponse:
        if data.email:
            existing_email = await self.repo.get_by_email(data.email)
            if existing_email:
                raise ConflictException("Email already exists")

        existing_license = await self.repo.get_by_license(data.license_number)
        if existing_license:
            raise ConflictException("A doctor with this license number already exists")

        # Resolve actor user
        actor_user = await self.auth_repo.get_by_id(user_id) if user_id else None
        if actor_user and actor_user.role and actor_user.role.name == UserRole.PATIENT:
            raise ForbiddenException("Patients cannot create doctors")

        # Determine hospital_id: prioritize explicit tenant override or actor's tenant hospital_id
        from app.core.dependencies import resolve_tenant_id
        resolved_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(actor_user)

        target_user = None
        if data.user_id:
            target_user = await self.auth_repo.get_by_id(data.user_id)
            if not target_user:
                raise NotFoundException(f"User with ID {data.user_id} not found")
            if resolved_hospital_id is not None:
                if target_user.hospital_id and target_user.hospital_id != resolved_hospital_id:
                    raise BadRequestException(f"User with ID {data.user_id} belongs to another hospital and cannot be linked")
            elif target_user.hospital_id:
                resolved_hospital_id = target_user.hospital_id

        if resolved_hospital_id is None and data.department_id:
            dept = await self.dept_repo.get_by_id(data.department_id)
            if dept and dept.hospital_id:
                resolved_hospital_id = dept.hospital_id

        await self._validate_department(data.department_id, hospital_id=resolved_hospital_id)

        if resolved_hospital_id is not None:
            from app.services.subscription_service import SubscriptionService

            await SubscriptionService(self.db).enforce_doctor_limit(resolved_hospital_id)

        # Save uploaded image file if provided, otherwise use URL from data
        profile_image_path: Optional[str] = data.profile_image
        if image_file and image_file.filename:
            profile_image_path = await save_doctor_image(image_file)

        dump = data.model_dump()
        dump["profile_image"] = profile_image_path
        dump["hospital_id"] = resolved_hospital_id

        doctor = Doctor(doctor_code=generate_doctor_code(), **dump)
        try:
            doctor = await self.repo.create(doctor)
        except IntegrityError as exc:
            self._raise_doctor_integrity_error(exc)
        await self.audit_repo.create("create", "doctors", user_id=user_id, resource_id=str(doctor.id), hospital_id=resolved_hospital_id)
        return DoctorResponse.model_validate(doctor)

    async def onboard(
        self,
        data: DoctorOnboardCreate,
        actor: User,
        image_file: Optional[UploadFile] = None,
        hospital_id: Optional[int] = None,
    ) -> DoctorOnboardResponse:
        role_name = actor.role.name if actor.role else None
        if role_name == UserRole.PATIENT:
            raise ForbiddenException("Patients cannot onboard doctors")

        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(actor)

        email_norm = data.email.strip().lower()
        if await self.auth_repo.get_by_email(email_norm):
            raise ConflictException("Email already registered")
        if data.phone and await self.auth_repo.get_by_phone(data.phone):
            raise ConflictException("Phone number already registered")
        if await self.repo.get_by_email(email_norm):
            raise ConflictException("A doctor with this email already exists")
        existing_license = await self.repo.get_by_license(data.license_number)
        if existing_license:
            raise ConflictException("A doctor with this license number already exists")
        await self._validate_department(data.department_id, hospital_id=target_hospital_id)

        if target_hospital_id is not None:
            from app.services.subscription_service import SubscriptionService

            await SubscriptionService(self.db).enforce_doctor_limit(target_hospital_id)

        role = await self.rbac_repo.get_role_by_name(UserRole.DOCTOR)
        if not role:
            raise BadRequestException("Doctor role not seeded")

        profile_image_path: Optional[str] = None
        if image_file and image_file.filename:
            profile_image_path = await save_doctor_image(image_file)
        elif data.profile_image:
            if data.profile_image.startswith("data:image/") or len(data.profile_image) > 500:
                profile_image_path = await save_doctor_base64_image(data.profile_image)
            else:
                profile_image_path = data.profile_image

        full_name = f"{data.first_name} {data.last_name}".strip()

        user = User(
            user_code=generate_user_code(),
            email=email_norm,
            hashed_password=get_password_hash(data.password),
            full_name=full_name,
            phone=data.phone,
            role_id=role.id,
            hospital_id=target_hospital_id,
            profile_image=profile_image_path,
            gender=data.gender.value if data.gender else None,
            date_of_birth=data.date_of_birth,
            is_active=True,
            is_verified=True,
        )
        try:
            user = await self.auth_repo.create(user)
            doctor = Doctor(
                doctor_code=generate_doctor_code(),
                user_id=user.id,
                hospital_id=target_hospital_id,
                first_name=data.first_name,
                last_name=data.last_name,
                specialization=data.specialization,
                qualification=data.qualification,
                experience=data.experience,
                phone=data.phone,
                email=email_norm,
                department_id=data.department_id,
                consultation_fee=data.consultation_fee,
                license_number=data.license_number,
                availability_status=data.availability_status,
                profile_image=profile_image_path,
                bio=data.bio,
            )
            doctor = await self.repo.create(doctor)
        except IntegrityError as exc:
            self._raise_doctor_integrity_error(exc)

        user = await self.auth_repo.get_by_id(user.id)
        await self.audit_repo.create("create", "users", user_id=actor.id, resource_id=str(user.id), hospital_id=target_hospital_id)
        await self.audit_repo.create("create", "doctors", user_id=actor.id, resource_id=str(doctor.id), hospital_id=target_hospital_id)

        return DoctorOnboardResponse(
            doctor=DoctorResponse.model_validate(doctor),
            user=DoctorOnboardUserSummary(
                id=user.id,
                user_code=user.user_code,
                email=user.email,
                full_name=user.full_name,
                phone=user.phone,
                role_name=user.role.name if user.role else UserRole.DOCTOR,
                hospital_id=user.hospital_id,
                gender=user.gender,
                date_of_birth=user.date_of_birth,
                is_active=user.is_active,
            ),
        )

    async def update(
        self,
        doctor_id: int,
        data: DoctorUpdate,
        user_id: int,
        image_file: Optional[UploadFile] = None,
        current_user = None,
    ) -> DoctorOnboardResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        doctor = await self.repo.get_by_id(doctor_id, hospital_id=hospital_id)
        if not doctor:
            raise NotFoundException("Doctor not found")

        if data.email and data.email != doctor.email:
            existing_email = await self.repo.get_by_email(data.email)
            if existing_email:
                raise ConflictException("Email already exists")
            existing_user_email = await self.auth_repo.get_by_email(data.email)
            if existing_user_email and existing_user_email.id != doctor.user_id:
                raise ConflictException("Email already registered to another user")

        if data.phone and data.phone != doctor.phone:
            existing_user_phone = await self.auth_repo.get_by_phone(data.phone)
            if existing_user_phone and existing_user_phone.id != doctor.user_id:
                raise ConflictException("Phone number already registered to another user")

        if data.license_number and data.license_number != doctor.license_number:
            existing_license = await self.repo.get_by_license(data.license_number)
            if existing_license:
                raise ConflictException("A doctor with this license number already exists")

        if data.department_id is not None:
            await self._validate_department(data.department_id)

        update_data = data.model_dump(exclude_unset=True)

        # User-only fields — do not apply to Doctor model
        password = update_data.pop("password", None)
        gender = update_data.pop("gender", None)
        date_of_birth = update_data.pop("date_of_birth", None)

        # If a new image file is uploaded, save it and override profile_image
        if image_file and image_file.filename:
            profile_image_path = await save_doctor_image(image_file)
            update_data["profile_image"] = profile_image_path
        elif "profile_image" in update_data and update_data["profile_image"]:
            val = update_data["profile_image"]
            if val.startswith("data:image/") or len(val) > 500:
                update_data["profile_image"] = await save_doctor_base64_image(val)
        else:
            # Remove profile_image from update if no file provided so existing value stays
            update_data.pop("profile_image", None)

        for key, value in update_data.items():
            setattr(doctor, key, value)

        try:
            doctor = await self.repo.update(doctor)

            # Synchronise the updated details with the associated User record
            user = None
            if doctor.user_id:
                user = await self.auth_repo.get_by_id(doctor.user_id)
                if user:
                    user.full_name = f"{doctor.first_name} {doctor.last_name}".strip()
                    if data.email:
                        user.email = data.email.strip().lower()
                    if data.phone:
                        user.phone = data.phone
                    if password:
                        user.hashed_password = get_password_hash(password)
                    if gender is not None:
                        user.gender = gender.value if hasattr(gender, "value") else gender
                    if date_of_birth is not None:
                        user.date_of_birth = date_of_birth
                    if "profile_image" in update_data:
                        user.profile_image = update_data["profile_image"]
                    await self.auth_repo.update(user)
                    user = await self.auth_repo.get_by_id(user.id)

        except IntegrityError as exc:
            self._raise_doctor_integrity_error(exc)
        await self.audit_repo.create("update", "doctors", user_id=user_id, resource_id=str(doctor.id))

        if not user and doctor.user_id:
            user = await self.auth_repo.get_by_id(doctor.user_id)

        return DoctorOnboardResponse(
            doctor=DoctorResponse.model_validate(doctor),
            user=DoctorOnboardUserSummary(
                id=user.id if user else 0,
                user_code=user.user_code if user else "",
                email=user.email if user else (doctor.email or ""),
                full_name=user.full_name if user else f"{doctor.first_name} {doctor.last_name}".strip(),
                phone=user.phone if user else doctor.phone,
                role_name=user.role.name if user and user.role else UserRole.DOCTOR,
                hospital_id=user.hospital_id if user else None,
                gender=user.gender if user else None,
                date_of_birth=user.date_of_birth if user else None,
                is_active=user.is_active if user else False,
            ),
        )


    async def delete(self, doctor_id: int, user_id: int, current_user = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        doctor = await self.repo.get_by_id(doctor_id, hospital_id=hospital_id)
        if not doctor:
            raise NotFoundException("Doctor not found")
        await self.repo.soft_delete(doctor)
        if doctor.user_id:
            from app.models.user_model import User
            user = await self.db.get(User, doctor.user_id)
            if user:
                user.is_active = False
        await self.audit_repo.create("delete", "doctors", user_id=user_id, resource_id=str(doctor.id))

    async def search(self, q: str, page: int = 1, size: int = 20, current_user: User | None = None):
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        q_stripped = q.strip() if q else ""
        skip = (page - 1) * size
        items = await self.repo.search(q_stripped, skip=skip, limit=size, hospital_id=hospital_id)
        total = await self.repo.count_search(q_stripped, hospital_id=hospital_id)
        return build_paginated_result(
            [DoctorResponse.model_validate(d) for d in items], total, page, size
        )

    async def list_available(self, current_user: User | None = None) -> list[DoctorResponse]:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        doctors = await self.repo.list_available(hospital_id=hospital_id)
        return [DoctorResponse.model_validate(d) for d in doctors]

    async def get_appointments(self, doctor_id: int, current_user = None) -> DoctorAppointmentListResponse:
        await self.get_by_id(doctor_id, current_user=current_user)
        appointments = await self.repo.get_appointments(doctor_id)
        items = [AppointmentResponse.model_validate(a) for a in appointments]
        return DoctorAppointmentListResponse(items=items, total=len(items))

    async def get_schedule(self, doctor_id: int, current_user = None) -> list[DoctorScheduleResponse]:
        await self.get_by_id(doctor_id, current_user=current_user)
        schedules = await self.repo.get_schedule(doctor_id)
        return [DoctorScheduleResponse.model_validate(s) for s in schedules]

    async def add_schedule(self, doctor_id: int, data: DoctorScheduleCreate, user_id: int, current_user = None) -> DoctorScheduleResponse:
        await self.get_by_id(doctor_id, current_user=current_user)
        if data.start_time >= data.end_time:
            raise ConflictException("Start time must be before end time")

        # Check for overlaps
        existing_schedules = await self.repo.get_schedule(doctor_id)
        for sched in existing_schedules:
            if sched.day_of_week == data.day_of_week:
                if not (data.end_time <= sched.start_time or data.start_time >= sched.end_time):
                    raise ConflictException("Schedule overlaps with an existing slot")

        schedule = DoctorSchedule(doctor_id=doctor_id, **data.model_dump())
        schedule = await self.repo.add_schedule(schedule)
        await self.audit_repo.create("create", "doctor_schedules", user_id=user_id, resource_id=str(schedule.id))
        return DoctorScheduleResponse.model_validate(schedule)

    async def update_medical_record(
        self,
        record_id: int,
        report_title: str | None,
        report_type: str | None,
        diagnosis: str | None,
        notes: str | None,
        user_id: int,
        hospital_id: int | None = None,
        current_user: Any | None = None,
    ):
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        record = await self.repo.get_medical_record_by_id(record_id, hospital_id=target_hospital_id)
        if not record:
            raise NotFoundException("Medical record not found")

        if report_title is not None:
            record.report_title = report_title
        if report_type is not None:
            record.report_type = report_type
        if diagnosis is not None:
            record.diagnosis = diagnosis
        if notes is not None:
            record.notes = notes

        await self.repo.update_medical_record(record)
        await self.audit_repo.create("update", "doctor_medical_records", user_id=user_id, resource_id=str(record.id))
        
        from app.schemas.doctor_medical_record_schema import MedicalRecordResponse
        return MedicalRecordResponse.model_validate(record)

    async def delete_medical_record(
        self,
        record_id: int,
        user_id: int,
        hospital_id: int | None = None,
        current_user: Any | None = None,
    ) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        record = await self.repo.get_medical_record_by_id(record_id, hospital_id=target_hospital_id)
        if not record:
            raise NotFoundException("Medical record not found")

        await self.repo.delete_medical_record(record)
        await self.audit_repo.create("delete", "doctor_medical_records", user_id=user_id, resource_id=str(record.id))

    async def delete_all_schedules(self, doctor_id: int, user_id: int) -> None:
        # Validate doctor exists
        await self.get_by_id(doctor_id)

        # Check if any schedules exist
        count = await self.repo.count_schedules(doctor_id)
        if count == 0:
            raise NotFoundException("No schedule slots found for this doctor")

        await self.repo.delete_all_schedules(doctor_id)
        await self.audit_repo.create("delete", "doctor_schedules", user_id=user_id, resource_id=str(doctor_id))

    async def delete_schedule_slot(self, doctor_id: int, slot_id: int, user_id: int) -> None:
        # Validate doctor exists
        await self.get_by_id(doctor_id)

        # Get the schedule slot
        slot = await self.repo.get_schedule_slot(doctor_id, slot_id)
        if not slot:
            raise NotFoundException("Schedule slot not found")

        await self.repo.delete_schedule_slot(slot)
        await self.audit_repo.create("delete", "doctor_schedules", user_id=user_id, resource_id=str(slot_id))

    async def update_schedule_slot(
        self, doctor_id: int, slot_id: int, data: DoctorScheduleUpdate, user_id: int
    ) -> DoctorScheduleResponse:
        await self.get_by_id(doctor_id)
        slot = await self.repo.get_schedule_slot(doctor_id, slot_id)
        if not slot:
            raise NotFoundException("Schedule slot not found")

        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            return DoctorScheduleResponse.model_validate(slot)

        new_day = update_data.get("day_of_week", slot.day_of_week)
        new_start = update_data.get("start_time", slot.start_time)
        new_end = update_data.get("end_time", slot.end_time)

        if new_start >= new_end:
            raise ConflictException("Start time must be before end time")

        existing_schedules = await self.repo.get_schedule(doctor_id)
        for sched in existing_schedules:
            if sched.id != slot_id and sched.day_of_week == new_day:
                if not (new_end <= sched.start_time or new_start >= sched.end_time):
                    raise ConflictException("Schedule overlaps with an existing slot")

        for key, val in update_data.items():
            setattr(slot, key, val)

        slot = await self.repo.update_schedule_slot(slot)
        await self.audit_repo.create("update", "doctor_schedules", user_id=user_id, resource_id=str(slot.id))
        return DoctorScheduleResponse.model_validate(slot)

    async def update_doctor_schedule(
        self, doctor_id: int, data_list: list[DoctorScheduleCreate], user_id: int
    ) -> list[DoctorScheduleResponse]:
        await self.get_by_id(doctor_id)
        await self.repo.delete_all_schedules(doctor_id)

        created_slots = []
        for slot_data in data_list:
            if slot_data.start_time >= slot_data.end_time:
                raise ConflictException(f"Start time must be before end time for day {slot_data.day_of_week}")
            schedule = DoctorSchedule(doctor_id=doctor_id, **slot_data.model_dump())
            schedule = await self.repo.add_schedule(schedule)
            created_slots.append(schedule)

        await self.audit_repo.create("update", "doctor_schedules", user_id=user_id, resource_id=str(doctor_id))
        return [DoctorScheduleResponse.model_validate(s) for s in created_slots]

    async def generate_doctor_bulk_template(self, hospital_id: int | None = None, current_user: Any = None):
        from io import BytesIO
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        from app.core.dependencies import resolve_tenant_id

        if hospital_id is None and current_user is not None:
            role_name = current_user.role.name.lower() if current_user.role and current_user.role.name else ""
            if role_name not in ("super admin", "super_admin"):
                hospital_id = resolve_tenant_id(current_user)

        sample_dept_name = "Cardiology"
        hospital_departments = []
        if self.db is not None and hospital_id is not None:
            hospital_departments = await self.dept_repo.list_all(hospital_id=hospital_id, limit=None)
            if hospital_departments:
                sample_dept_name = hospital_departments[0].department_name

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Doctor Bulk Template"

        headers = [
            "First Name *", "Last Name *", "Specialization *", "Qualification", "Experience *", 
            "Phone *", "Email *", "Password *", "Department Name *", "Consultation Fee *", 
            "License Number *", "Availability Status", "Bio", "Gender *", "Date of Birth"
        ]
        ws.append(headers)

        sample_row = [
            "Ramesh",
            "Sharma",
            "Cardiology",
            "MBBS, MD",
            8,
            "9876502001",
            "ramesh.sharma.bulk@example.com",
            "Doctor@123",
            sample_dept_name,
            800,
            "DOC-BULK-001",
            "available",
            "Cardiologist with 8 years of experience",
            "Male",
            "1985-06-15"
        ]
        ws.append(sample_row)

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

        if hospital_departments:
            ws_dept = wb.create_sheet(title="Available Departments")
            ws_dept.append(["Department Code", "Department Name"])
            ws_dept.row_dimensions[1].height = 24
            for cell in ws_dept[1]:
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.font = Font(name="Calibri", size=11, bold=True)
                cell.fill = PatternFill(start_color="DCE6F1", end_color="DCE6F1", fill_type="solid")
            for dept in hospital_departments:
                ws_dept.append([dept.department_code or "", dept.department_name])
            for col in ws_dept.columns:
                max_len = max(len(str(cell.value or "")) for cell in col)
                col_letter = get_column_letter(col[0].column)
                ws_dept.column_dimensions[col_letter].width = max(max_len + 4, 18)

        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    async def import_doctors_from_excel(self, file_content: bytes, actor: User, hospital_id: int | None = None) -> dict:
        from io import BytesIO
        import openpyxl
        from datetime import datetime, date
        from pydantic import ValidationError
        from app.core.exceptions import BadRequestException, ConflictException, NotFoundException
        from app.core.dependencies import resolve_tenant_id

        if hospital_id is None and actor is not None:
            role_name = actor.role.name.lower() if actor.role and actor.role.name else ""
            if role_name not in ("super admin", "super_admin"):
                hospital_id = resolve_tenant_id(actor)
        target_hospital_id = hospital_id

        wb = openpyxl.load_workbook(BytesIO(file_content))
        ws = wb.active

        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        if not header_row:
            raise BadRequestException("The uploaded file is empty or has no headers.")

        headers = [str(h).replace("*", "").strip().lower() for h in header_row if h is not None]
        required_headers = {
            "first name", "last name", "specialization", "experience", 
            "phone", "email", "password", "license number",
            "department name", "consultation fee", "gender"
        }
        if not required_headers.issubset(set(headers)):
            raise BadRequestException("Missing required headers in the upload template.")
            
        total_rows = 0
        created = 0
        failed = 0
        errors = []
        
        seen_phones = set()
        seen_emails = set()
        seen_licenses = set()
        
        header_mapping = {
            "first name": "first_name",
            "last name": "last_name",
            "specialization": "specialization",
            "qualification": "qualification",
            "experience": "experience",
            "phone": "phone",
            "email": "email",
            "password": "password",
            "department name": "department_name",
            "consultation fee": "consultation_fee",
            "license number": "license_number",
            "availability status": "availability_status",
            "bio": "bio",
            "gender": "gender",
            "date of birth": "date_of_birth"
        }
        
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if all(cell is None for cell in row):
                continue
                
            total_rows += 1
            row_dict = {}
            for header, val in zip(headers, row):
                mapped_key = header_mapping.get(header)
                if not mapped_key:
                    continue
                if val is None or str(val).strip() == "" or str(val).strip().lower() == "none":
                    row_dict[mapped_key] = None
                else:
                    row_dict[mapped_key] = str(val).strip()
                    
            try:
                # Experience
                exp_raw = row_dict.get("experience")
                if exp_raw is not None:
                    try:
                        row_dict["experience"] = int(float(exp_raw))
                    except ValueError:
                        raise BadRequestException("Experience must be a valid integer.")
                
                # Consultation Fee
                fee_raw = row_dict.get("consultation_fee")
                if fee_raw is not None:
                    try:
                        row_dict["consultation_fee"] = float(fee_raw)
                    except ValueError:
                        raise BadRequestException("Consultation fee must be a valid number.")

                # DOB parsing
                dob_raw = row_dict.get("date_of_birth")
                if dob_raw:
                    try:
                        if isinstance(dob_raw, (datetime, date)):
                            row_dict["date_of_birth"] = dob_raw if isinstance(dob_raw, date) else dob_raw.date()
                        else:
                            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S"):
                                try:
                                    row_dict["date_of_birth"] = datetime.strptime(dob_raw, fmt).date()
                                    break
                                except ValueError:
                                    continue
                            else:
                                raise ValueError(f"Invalid date format '{dob_raw}'. Expected YYYY-MM-DD.")
                    except Exception as ex:
                        raise BadRequestException(str(ex))
                
                # Phone duplicate check
                phone = row_dict.get("phone")
                if phone:
                    if phone in seen_phones:
                        raise BadRequestException(f"Duplicate phone '{phone}' in upload file.")
                    seen_phones.add(phone)
                    
                # Email duplicate check
                email = row_dict.get("email")
                if email:
                    email_lower = email.lower()
                    if email_lower in seen_emails:
                        raise BadRequestException(f"Duplicate email '{email}' in upload file.")
                    seen_emails.add(email_lower)
                    
                # License Number duplicate check
                lic = row_dict.get("license_number")
                if lic:
                    if lic in seen_licenses:
                        raise BadRequestException(f"Duplicate license number '{lic}' in upload file.")
                    seen_licenses.add(lic)
                
                # Resolve Department Name
                dept_name = row_dict.pop("department_name", None)
                dept_id_val = None
                if dept_name:
                    dept = await self.dept_repo.get_by_name(dept_name, hospital_id=target_hospital_id)
                    if not dept:
                        raise BadRequestException(f"Department '{dept_name}' not found for this hospital.")
                    dept_id_val = dept.department_id
                row_dict["department_id"] = dept_id_val
                
                # Availability status normalization
                availability_status = row_dict.get("availability_status")
                if availability_status is None:
                    row_dict["availability_status"] = "available"
                
                # Build DoctorOnboardCreate
                onboard_data = DoctorOnboardCreate(**row_dict)
                
                async with self.db.begin_nested():
                    await self.onboard(onboard_data, actor, hospital_id=target_hospital_id)
                    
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

    async def export_doctors(
        self,
        format_type: str,
        department_id: int | None = None,
        availability_status: str | None = None,
        hospital_id: int | None = None,
        current_user: Any = None,
    ):
        from io import BytesIO
        from datetime import datetime, date
        from sqlalchemy import select
        from app.models.user_model import User
        from app.models.department_model import Department
        from app.core.dependencies import resolve_tenant_id
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell
        from app.utils.excel_branding import auto_fit_columns
        
        if hospital_id is None and current_user is not None:
            role_name = current_user.role.name.lower() if current_user.role and current_user.role.name else ""
            if role_name not in ("super admin", "super_admin"):
                hospital_id = resolve_tenant_id(current_user)

        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)

        from sqlalchemy.orm import joinedload
        query = select(Doctor, User).options(joinedload(Doctor.department)).outerjoin(User, Doctor.user_id == User.id).where(Doctor.is_deleted == False)
        if hospital_id is not None:
            query = query.where(Doctor.hospital_id == hospital_id)
        if department_id:
            query = query.where(Doctor.department_id == department_id)
        if availability_status:
            query = query.where(Doctor.availability_status == availability_status)
            
        query = query.order_by(Doctor.created_at.desc())
        result = await self.db.execute(query)
        rows = result.all()
        
        if format_type == "excel":
            import base64
            import os
            import openpyxl
            from openpyxl.styles import Alignment, Font, PatternFill
            from openpyxl.utils import get_column_letter

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Doctors Export"

            headers = [
                "Sr. No.", "Doctor Code", "First Name", "Last Name", "Gender",
                "Date of Birth", "Phone", "Email", "Specialization", "Qualification",
                "Experience", "License Number", "Department Name", "Consultation Fee",
                "Status", "Created At"
            ]
            last_col_letter = get_column_letter(len(headers))

            # Resolve hospital logo (bounded to fit neatly within header rows 1-3, preserving aspect ratio)
            logo_img = None
            try:
                from openpyxl.drawing.image import Image as XLImage

                logo_source = None
                raw_logo_path = getattr(branding, "logo_path", None)
                raw_data_uri = getattr(branding, "logo_data_uri", None)
                if raw_logo_path and os.path.exists(raw_logo_path):
                    logo_source = raw_logo_path
                elif raw_data_uri and "," in raw_data_uri:
                    b64_part = raw_data_uri.split(",", 1)[1].strip()
                    logo_source = BytesIO(base64.b64decode(b64_part))

                if logo_source is not None:
                    logo_img = XLImage(logo_source)
                    max_w_px = 140
                    max_h_px = 80
                    orig_w = getattr(logo_img, "width", 0) or 0
                    orig_h = getattr(logo_img, "height", 0) or 0
                    if orig_w > 0 and orig_h > 0:
                        scale = min(max_w_px / orig_w, max_h_px / orig_h)
                        logo_img.width = max(1, int(round(orig_w * scale)))
                        logo_img.height = max(1, int(round(orig_h * scale)))
                    else:
                        logo_img.width = max_w_px
                        logo_img.height = 50
                    ws.add_image(logo_img, "A1")
            except Exception:
                logo_img = None

            # Set compact row dimensions for header area; expand Row 4 only if logo exceeds Rows 1-3
            r1_h, r2_h, r3_h, r4_h = 26.0, 22.0, 20.0, 10.0
            if logo_img is not None:
                needed_pt = (logo_img.height * 72.0 / 96.0) + 4.0
                current_pt = r1_h + r2_h + r3_h
                if needed_pt > current_pt:
                    r4_h = max(r4_h, round(needed_pt - current_pt + 4.0, 1))
            ws.row_dimensions[1].height = r1_h
            ws.row_dimensions[2].height = r2_h
            ws.row_dimensions[3].height = r3_h
            ws.row_dimensions[4].height = r4_h

            text_start_col = 2 if logo_img is not None else 1
            text_start_letter = get_column_letter(text_start_col)

            hospital_name = getattr(branding, "hospital_name", None) or "NexaCare Hospital"
            hospital_address = getattr(branding, "hospital_address", None)
            hospital_phone = getattr(branding, "hospital_phone", None)
            hospital_email = getattr(branding, "hospital_email", None)
            hospital_website = getattr(branding, "hospital_website", None)

            # Row 1: Hospital Name
            c1 = ws.cell(row=1, column=text_start_col, value=sanitize_excel_cell(hospital_name))
            c1.font = Font(size=14, bold=True, color="2563EB")
            c1.alignment = Alignment(horizontal="left", vertical="center")

            # Row 2: Hospital Address + Phone + Email + Website
            sub_info = []
            if hospital_address:
                sub_info.append(hospital_address)
            if hospital_phone:
                sub_info.append(f"Phone: {hospital_phone}")
            if hospital_email:
                sub_info.append(f"Email: {hospital_email}")
            if hospital_website:
                sub_info.append(f"Web: {hospital_website}")
            c2 = ws.cell(row=2, column=text_start_col, value=sanitize_excel_cell(" | ".join(sub_info) if sub_info else "Doctor Management System"))
            c2.font = Font(size=9, italic=True, color="475569")
            c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

            # Row 3: Export Title + Generated Date + Total Records
            gen_time = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
            c3 = ws.cell(
                row=3,
                column=text_start_col,
                value=sanitize_excel_cell(f"DOCTORS REPORT  |  Generated At: {gen_time}  |  Total Records: {len(rows)}"),
            )
            c3.font = Font(size=10, bold=True, color="1E293B")
            c3.alignment = Alignment(horizontal="left", vertical="center")

            # Merge header text across B-<last> (or A-<last> when no logo) so text sits immediately beside Column A logo
            ws.merge_cells(f"{text_start_letter}1:{last_col_letter}1")
            ws.merge_cells(f"{text_start_letter}2:{last_col_letter}2")
            ws.merge_cells(f"{text_start_letter}3:{last_col_letter}3")

            # Row 5: Table Headers (matching Billing Export styling)
            header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True, size=10)
            header_align = Alignment(horizontal="left", vertical="center", wrap_text=True)
            for col_idx, header in enumerate(headers, start=1):
                cell = ws.cell(row=5, column=col_idx, value=sanitize_excel_cell(header))
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = header_align
            ws.row_dimensions[5].height = 24
            
            for sr_no, (p, u) in enumerate(rows, start=1):
                row = [
                    sanitize_excel_cell(sr_no),
                    sanitize_excel_cell(p.doctor_code),
                    sanitize_excel_cell(p.first_name),
                    sanitize_excel_cell(p.last_name),
                    sanitize_excel_cell(u.gender if u and u.gender else ""),
                    sanitize_excel_cell(str(u.date_of_birth) if u and u.date_of_birth else ""),
                    sanitize_excel_cell(p.phone or ""),
                    sanitize_excel_cell(p.email or ""),
                    sanitize_excel_cell(p.specialization or ""),
                    sanitize_excel_cell(p.qualification or ""),
                    sanitize_excel_cell(p.experience if p.experience is not None else ""),
                    sanitize_excel_cell(p.license_number or ""),
                    sanitize_excel_cell(p.department.department_name if p.department else ""),
                    sanitize_excel_cell(p.consultation_fee if p.consultation_fee is not None else ""),
                    sanitize_excel_cell(p.availability_status or ""),
                    sanitize_excel_cell(format_datetime_ist_12h(p.created_at, assume_utc_if_naive=True, empty="") if isinstance(p.created_at, datetime) else str(p.created_at))
                ]
                ws.append(row)

            ws.freeze_panes = "A6"
            ws.auto_filter.ref = f"A5:{last_col_letter}{ws.max_row}"

            auto_fit_columns(ws)
            if logo_img is not None:
                needed_col_a_width = round((logo_img.width + 12) / 7.2, 1)
                ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 12, needed_col_a_width)

            try:
                ws.print_title_rows = "5:5"
                ws.sheet_view.showGridLines = True
                ws.oddFooter.center.text = f"{hospital_name} - Doctors Report | Page &P of &N"
            except Exception:
                pass

            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            
        elif format_type == "pdf":
            from jinja2 import Environment, FileSystemLoader
            from app.utils.pdf_generator import html_to_pdf
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from xhtml2pdf import default
            import os
            
            font_path = os.path.abspath("app/static/fonts/DejaVuSans.ttf")
            if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames() and os.path.exists(font_path):
                pdfmetrics.registerFont(TTFont("DejaVuSans", font_path))
                
            default.DEFAULT_FONT["dejavusans"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-bold"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-oblique"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-boldoblique"] = "DejaVuSans"
            
            env = Environment(loader=FileSystemLoader("app/templates"))
            template = env.get_template("doctors_export_template.html")
            
            formatted_doctors = []
            for p, u in rows:
                formatted_doctors.append({
                    "doctor_code": p.doctor_code,
                    "full_name": f"{p.first_name} {p.last_name}".strip(),
                    "gender": u.gender if u and u.gender else "-",
                    "dob": str(u.date_of_birth) if u and u.date_of_birth else "-",
                    "phone": p.phone or "-",
                    "email": p.email or "-",
                    "specialization": p.specialization or "-",
                    "qualification": p.qualification or "-",
                    "department_name": p.department.department_name if p.department else "-",
                    "status": p.availability_status or "-",
                    "created_at": format_datetime_ist_12h(p.created_at, assume_utc_if_naive=True, empty="") if isinstance(p.created_at, datetime) else str(p.created_at),
                })
                
            html_content = template.render(
                doctors=formatted_doctors,
                generated_at=format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
                hospital_name=branding.hospital_name,
                hospital_address=branding.hospital_address,
                hospital_phone=branding.hospital_phone,
                hospital_email=branding.hospital_email,
                hospital_website=branding.hospital_website,
                logo_data_uri=branding.logo_data_uri,
                logo_base64=branding.logo_base64,
                is_nabh_accredited=branding.is_nabh_accredited,
                accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
                report_title="Doctors Report",
                total_records=len(rows),
            )
            
            pdf_data = html_to_pdf(html_content)
            return pdf_data, "application/pdf"
        else:
            raise BadRequestException("Format must be 'excel' or 'pdf'")

