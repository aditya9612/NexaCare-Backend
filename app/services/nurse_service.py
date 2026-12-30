from datetime import date, datetime, time, timedelta
import inspect
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import LabOrderStatus
from app.core.exceptions import BadRequestException, ConflictException, ForbiddenException, NotFoundException
from app.models.lab_model import TestOrder
from app.models.nurse_model import Nurse, NurseAttendance, NurseHandoverNote, NurseShift, PatientVital
from app.models.user_model import User
from app.repositories.nurse_repository import (
    NurseAttendanceRepository,
    NurseHandoverNoteRepository,
    NurseNotificationRepository,
    NursePatientAssignmentRepository,
    NursePatientLabTestRepository,
    NursePatientVitalRepository,
    NurseRepository,
    NurseShiftRepository,
    NurseTaskRepository,
)
from app.repositories.audit_repository import AuditRepository
from app.repositories.department_repository import DepartmentRepository
from app.repositories.auth_repository import AuthRepository
from app.schemas.patient_schema import PatientResponse
from app.schemas.nurse_schema import (
    NurseAssignedPatientProfileResponse,
    NurseAssignedPatientStatusResponse,
    NurseAttendanceCreate,
    NurseAttendanceResponse,
    NurseCreate,
    NurseHandoverActionRequest,
    NurseHandoverHistoryResponse,
    NurseHandoverNoteCreate,
    NurseHandoverNoteResponse,
    NurseHandoverNoteUpdate,
    NurseNotificationResponse,
    NurseResponse,
    NurseDetailResponse,
    NurseShiftCreate,
    NurseShiftDetailsResponse,
    NurseShiftResponse,
    NurseShiftUpdate,
    NurseUpdate,
    PatientVitalCreate,
    PatientVitalResponse,
    PatientVitalUpdate,
    NurseTaskResponse,
    NurseTaskCreateResponse,
    NurseTaskStatusUpdate,
    NursePatientLabTestResponse,
    NurseTaskCreate,
    NursePatientAssignmentCreate,
    NursePatientAssignmentResponse,
    NurseDashboardResponse,
)
from app.schemas.department_schema import DepartmentResponse
from app.schemas.rbac_schema import RoleResponse
from app.schemas.staff_schema import StaffScheduleResponse
from app.utils.helpers import generate_nurse_code, get_now_ist, get_today_ist, utc_now
from app.utils.pagination import build_paginated_result


def scheduled_shift_end(attendance_date: date, start_time: time, end_time: time) -> datetime:
    if start_time < end_time:
        return datetime.combine(attendance_date, end_time)
    return datetime.combine(attendance_date + timedelta(days=1), end_time)


def apply_auto_checkout(
    attendance: NurseAttendance,
    start_time: time,
    end_time: time,
    now: datetime,
) -> bool:
    """Close an open attendance at shift end + 1 hour. Manual checkout is left unchanged."""
    if attendance.check_in_time is None or attendance.check_out_time is not None:
        return False
    deadline = scheduled_shift_end(attendance.attendance_date, start_time, end_time) + timedelta(hours=1)
    if now < deadline:
        return False
    attendance.check_out_time = deadline.time().replace(microsecond=0)
    attendance.status = "Late Departure"
    return True


class NurseService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = NurseRepository(db)
        self.shift_repo = NurseShiftRepository(db)
        self.attendance_repo = NurseAttendanceRepository(db)
        self.handover_repo = NurseHandoverNoteRepository(db)
        self.assignment_repo = NursePatientAssignmentRepository(db)
        self.lab_test_repo = NursePatientLabTestRepository(db)
        self.vital_repo = NursePatientVitalRepository(db)
        self.task_repo = NurseTaskRepository(db)
        self.notification_repo = NurseNotificationRepository(db)
        self.audit_repo = AuditRepository(db)
        self.dept_repo = DepartmentRepository(db)
        self.auth_repo = AuthRepository(db)

    async def _validate_department(self, department_id: int | None) -> None:
        if department_id is not None:
            dept = await self.dept_repo.get_by_id(department_id)
            if not dept:
                raise NotFoundException(f"Department with ID {department_id} not found")

    async def _get_nurse_or_raise(self, nurse_id: int, hospital_id: int | None = None) -> Nurse:
        if isinstance(self.repo, NurseRepository):
            staff_nurse, _ = await self.repo.get_by_staff_id_with_details(nurse_id, hospital_id=hospital_id)
            if staff_nurse:
                return staff_nurse
        nurse = await self.repo.get_by_id(nurse_id, hospital_id=hospital_id)
        if not nurse:
            raise NotFoundException("Nurse not found")
        return nurse

    async def _build_detail_list(self, items: list[Nurse]) -> list[NurseDetailResponse]:
        if isinstance(self.repo, NurseRepository):
            staff_map = await self.repo.get_staff_map_for_nurses(items)
        else:
            staff_map = {}
        return [self._to_detail_response(n, staff=staff_map.get(n.id)) for n in items]

    async def list_nurses(
        self,
        page: int = 1,
        size: int = 20,
        department_id: int | None = None,
        shift: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        hospital_id: int | None = None,
    ):
        skip = (page - 1) * size if (page is not None and size is not None) else None
        limit = size if size is not None else None
        items = await self.repo.list_all(
            skip=skip,
            limit=limit,
            department_id=department_id,
            shift=shift,
            sort_by=sort_by,
            sort_order=sort_order,
            hospital_id=hospital_id,
        )
        total = await self.repo.count_all(department_id=department_id, shift=shift, hospital_id=hospital_id)
        detail_items = await self._build_detail_list(items)
        return build_paginated_result(detail_items, total, page, size)

    @staticmethod
    def _to_detail_response(nurse: Nurse, staff: Any | None = None) -> NurseDetailResponse:
        user = nurse.user
        role = (user.role if user else None) or (staff.role if staff else None)
        dept = nurse.department or (staff.department if staff else None)

        dept_resp = DepartmentResponse.model_validate(dept) if dept else None
        role_resp = RoleResponse.model_validate(role) if role else None

        is_active = bool(user.is_active) if user else bool(getattr(staff, "status", 0) == 1)
        status_val = getattr(staff, "status", None)
        if status_val is None:
            status_val = 1 if is_active else 0

        return NurseDetailResponse(
            id=staff.id if staff else nurse.id,
            nurse_id=nurse.id,
            hospital_id=nurse.hospital_id if nurse.hospital_id is not None else (staff.hospital_id if staff else None),
            staff_id=staff.id if staff else None,
            staff_code=staff.staff_code if staff else None,
            nurse_code=nurse.nurse_code,
            user_id=nurse.user_id,
            license_number=nurse.license_number,
            department_id=nurse.department_id if nurse.department_id is not None else (staff.department_id if staff else None),
            shift=nurse.shift,
            created_at=nurse.created_at,
            updated_at=nurse.updated_at,
            deleted_at=getattr(staff, "deleted_at", None),
            full_name=(user.full_name if user and user.full_name else (staff.full_name if staff else "")),
            email=(user.email if user and user.email else (staff.email if staff else "")),
            phone=(user.phone if user and user.phone else (staff.phone if staff else None)),
            role_name=(role.name if role else (staff.role_name if staff else "Nurse")),
            status=status_val,
            is_active=is_active,
            gender=user.gender if user else None,
            date_of_birth=user.date_of_birth if user else None,
            address=user.address if user else None,
            profile_image=user.profile_image if user else None,
            department=dept_resp,
            role=role_resp,
        )

    async def get_by_id(self, nurse_id: int, hospital_id: int | None = None) -> NurseDetailResponse:
        nurse, staff = await self.repo.get_by_staff_id_with_details(nurse_id, hospital_id=hospital_id)
        if not nurse:
            nurse = await self.repo.get_by_id_with_details(nurse_id, hospital_id=hospital_id)
            if nurse:
                staff = await self.repo.get_staff_for_nurse(nurse)

        if not nurse:
            raise NotFoundException("Nurse not found")
        return self._to_detail_response(nurse, staff=staff)

    async def create(self, data: NurseCreate, user_id: int, hospital_id: int | None = None) -> NurseResponse:
        # Validate that the user exists
        user = await self.auth_repo.get_by_id(data.user_id)
        if not user:
            raise NotFoundException("User not found")

        # Validate that the user is not already registered as a nurse
        existing_nurse = await self.repo.get_by_user_id(data.user_id)
        if existing_nurse:
            raise ConflictException("User is already registered as a nurse")

        existing = await self.repo.get_by_license(data.license_number)
        if existing:
            raise ConflictException("License number already registered")
        await self._validate_department(data.department_id)
        target_hospital_id = hospital_id if hospital_id is not None else user.hospital_id
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for nurse creation.")
        if user.hospital_id is not None and target_hospital_id is not None and user.hospital_id != target_hospital_id:
            raise BadRequestException("User belongs to a different hospital")
        nurse = Nurse(nurse_code=generate_nurse_code(), hospital_id=target_hospital_id, **data.model_dump())
        nurse = await self.repo.create(nurse)
        await self.audit_repo.create("create", "nurses", user_id=user_id, resource_id=str(nurse.id))
        return NurseResponse.model_validate(nurse)

    async def update(self, nurse_id: int, data: NurseUpdate, user_id: int, hospital_id: int | None = None) -> NurseDetailResponse:
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        if data.license_number and data.license_number != nurse.license_number:
            existing = await self.repo.get_by_license(data.license_number)
            if existing:
                raise ConflictException("License number already registered")
        await self._validate_department(data.department_id)
        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(nurse, key, value)
        nurse = await self.repo.update(nurse)

        staff = await self.repo.get_staff_for_nurse(nurse) if isinstance(self.repo, NurseRepository) else None
        if staff and data.department_id is not None and staff.department_id != data.department_id:
            staff.department_id = data.department_id
            await self.db.flush()
            staff = await self.repo.get_staff_for_nurse(nurse)

        await self.audit_repo.create("update", "nurses", user_id=user_id, resource_id=str(nurse.id))
        detailed = await self.repo.get_by_id_with_details(nurse.id, hospital_id=hospital_id) or nurse
        return self._to_detail_response(detailed, staff=staff)

    async def delete(self, nurse_id: int, user_id: int, hospital_id: int | None = None) -> None:
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        if nurse.user_id:
            from app.models.user_model import User
            user = await self.db.get(User, nurse.user_id)
            if user:
                user.is_active = False
        staff = await self.repo.get_staff_for_nurse(nurse) if isinstance(self.repo, NurseRepository) else None
        if staff:
            staff.is_deleted = True
            staff.deleted_at = utc_now()
            staff.status = 0
        await self.repo.delete(nurse)
        await self.audit_repo.create("delete", "nurses", user_id=user_id, resource_id=str(nurse.id))

    async def search(self, q: str, page: int = 1, size: int = 20, hospital_id: int | None = None):
        skip = (page - 1) * size if (page is not None and size is not None) else None
        limit = size if size is not None else None
        items = await self.repo.search(q, skip=skip, limit=limit, hospital_id=hospital_id)
        total = await self.repo.count_search(q, hospital_id=hospital_id)
        detail_items = await self._build_detail_list(items)
        return build_paginated_result(detail_items, total, page, size)

    async def _resolve_staff_for_nurse(self, nurse: Nurse) -> Any | None:
        if isinstance(self.repo, NurseRepository):
            return await self.repo.get_staff_for_nurse(nurse)
        fn = getattr(self.repo, "get_staff_for_nurse", None)
        if callable(fn):
            res = fn(nurse)
            if inspect.isawaitable(res):
                return await res
        return None

    async def _get_staff_schedules(
        self, staff_id: int, active_only: bool = False
    ) -> list[Any]:
        if isinstance(self.repo, NurseRepository):
            return await self.repo.get_staff_schedules(staff_id, active_only=active_only)
        fn = getattr(self.repo, "get_staff_schedules", None)
        if callable(fn):
            res = fn(staff_id, active_only=active_only)
            if inspect.isawaitable(res):
                return list(await res)
        return []

    async def _get_staff_schedule_by_id(
        self, schedule_id: int, staff_id: int | None = None
    ) -> Any | None:
        if isinstance(self.repo, NurseRepository):
            return await self.repo.get_staff_schedule_by_id(schedule_id, staff_id=staff_id)
        fn = getattr(self.repo, "get_staff_schedule_by_id", None)
        if callable(fn):
            res = fn(schedule_id, staff_id=staff_id)
            if inspect.isawaitable(res):
                return await res
        return None

    @staticmethod
    def _next_occurrence_for_weekday(
        day_of_week: int, reference_date: date | None = None
    ) -> date:
        ref = reference_date or get_today_ist()
        delta = (day_of_week - ref.weekday()) % 7
        return ref + timedelta(days=delta)

    @classmethod
    def _staff_schedule_to_shift_response(
        cls, nurse_id: int, schedule: Any, reference_date: date | None = None
    ) -> NurseShiftResponse:
        weekday_names = (
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
            "Sunday",
        )
        day_idx = int(getattr(schedule, "day_of_week", 0))
        day_label = weekday_names[day_idx] if 0 <= day_idx < 7 else f"Day {day_idx}"
        is_active = bool(getattr(schedule, "is_active", True))
        return NurseShiftResponse(
            id=schedule.id,
            nurse_id=nurse_id,
            shift_name=f"{day_label} Duty Schedule",
            shift_date=cls._next_occurrence_for_weekday(day_idx, reference_date),
            start_time=schedule.start_time,
            end_time=schedule.end_time,
            status="Active" if is_active else "Inactive",
            notes=None,
            staff_id=getattr(schedule, "staff_id", None),
            staff_schedule_id=schedule.id,
            day_of_week=day_idx,
            source="staff_schedule",
            created_at=schedule.created_at,
            updated_at=schedule.updated_at,
        )

    async def _validate_staff_schedule(
        self,
        nurse: Nurse,
        staff_schedule_id: int | None,
        require_active: bool = True,
    ) -> Any | None:
        if staff_schedule_id is None:
            return None
        staff = await self._resolve_staff_for_nurse(nurse)
        if not staff:
            raise NotFoundException("Linked staff profile not found for this nurse")
        if getattr(staff, "status", 1) != 1:
            raise BadRequestException("Linked staff member is inactive")
        schedule = await self._get_staff_schedule_by_id(staff_schedule_id, staff_id=staff.id)
        if not schedule:
            raise NotFoundException(
                f"Staff duty schedule with ID {staff_schedule_id} not found for this nurse"
            )
        if require_active and not bool(getattr(schedule, "is_active", True)):
            raise BadRequestException(
                f"Staff duty schedule with ID {staff_schedule_id} is inactive"
            )
        return schedule

    @staticmethod
    def _build_task_response(
        task: Any, staff_id: int | None = None, staff_schedule: Any | None = None
    ) -> NurseTaskResponse:
        inst_dict = getattr(task, "__dict__", None)
        if staff_schedule is not None:
            sched_obj = staff_schedule
        elif isinstance(inst_dict, dict) and "_sa_instance_state" in inst_dict:
            sched_obj = inst_dict.get("staff_schedule")
        else:
            sched_obj = getattr(task, "staff_schedule", None)
        resolved_staff_id = staff_id if staff_id is not None else (
            getattr(sched_obj, "staff_id", None) if sched_obj else None
        )
        return NurseTaskResponse.model_validate(
            {
                "id": task.id,
                "nurse_id": getattr(task, "nurse_id", None),
                "staff_id": resolved_staff_id,
                "staff_schedule_id": getattr(task, "staff_schedule_id", None),
                "staff_schedule": (
                    StaffScheduleResponse.model_validate(sched_obj) if sched_obj else None
                ),
                "title": task.title,
                "description": getattr(task, "description", None),
                "patient_id": task.patient_id,
                "due_date": task.due_date,
                "priority": task.priority,
                "status": task.status,
                "created_at": task.created_at,
                "updated_at": task.updated_at,
            }
        )

    async def list_shifts(
        self,
        nurse_id: int,
        page: int = 1,
        size: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        shift_name: str | None = None,
        sort_by: str = "shift_date",
        sort_order: str = "desc",
        hospital_id: int | None = None,
    ):
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        resolved_nurse_id = nurse.id

        staff = await self._resolve_staff_for_nurse(nurse)
        staff_schedules = (
            await self._get_staff_schedules(staff.id) if staff else []
        )
        if staff_schedules:
            mapped = [
                self._staff_schedule_to_shift_response(resolved_nurse_id, s)
                for s in staff_schedules
            ]
            if start_date is not None:
                mapped = [m for m in mapped if m.shift_date >= start_date]
            if end_date is not None:
                mapped = [m for m in mapped if m.shift_date <= end_date]
            if shift_name is not None:
                mapped = [m for m in mapped if m.shift_name == shift_name]
            reverse = sort_order == "desc"
            mapped.sort(
                key=lambda m: getattr(m, sort_by, m.shift_date), reverse=reverse
            )
            total = len(mapped)
            skip = (page - 1) * size
            return build_paginated_result(
                mapped[skip : skip + size],
                total,
                page,
                size,
            )

        skip = (page - 1) * size
        items = await self.shift_repo.list_by_nurse(
            nurse_id=resolved_nurse_id,
            skip=skip,
            limit=size,
            start_date=start_date,
            end_date=end_date,
            shift_name=shift_name,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        total = await self.shift_repo.count_by_nurse(
            nurse_id=resolved_nurse_id,
            start_date=start_date,
            end_date=end_date,
            shift_name=shift_name,
        )
        return build_paginated_result(
            [NurseShiftResponse.model_validate(item) for item in items],
            total,
            page,
            size,
        )

    async def get_shift_details(
        self, nurse_id: int, hospital_id: int | None = None
    ) -> NurseShiftDetailsResponse:
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        staff = await self._resolve_staff_for_nurse(nurse)
        if staff:
            staff_schedules = await self._get_staff_schedules(staff.id, active_only=True)
            if not staff_schedules:
                staff_schedules = await self._get_staff_schedules(staff.id)
            if staff_schedules:
                today_ist = get_today_ist()
                primary = next(
                    (s for s in staff_schedules if s.day_of_week == today_ist.weekday()),
                    staff_schedules[0],
                )
                primary_shift = self._staff_schedule_to_shift_response(
                    nurse.id, primary, reference_date=today_ist
                )
                return NurseShiftDetailsResponse(
                    shift_name=primary_shift.shift_name,
                    shift_date=primary_shift.shift_date,
                    start_time=primary_shift.start_time,
                    end_time=primary_shift.end_time,
                    status=primary_shift.status,
                    notes=primary_shift.notes,
                    staff_id=staff.id,
                    staff_schedule_id=primary.id,
                    day_of_week=primary.day_of_week,
                    source="staff_schedule",
                    staff_schedules=[
                        StaffScheduleResponse.model_validate(s) for s in staff_schedules
                    ],
                )

        shift = await self.shift_repo.get_latest_by_nurse(nurse.id)
        if not shift:
            raise NotFoundException("No shift found for this nurse")
        return NurseShiftDetailsResponse(
            shift_name=shift.shift_name,
            shift_date=shift.shift_date,
            start_time=shift.start_time,
            end_time=shift.end_time,
            status=shift.status,
            notes=shift.notes,
        )

    async def create_shift(
        self, nurse_id: int, data: NurseShiftCreate, user_id: int
    ) -> NurseShiftResponse | list[NurseShiftResponse]:
        from datetime import date, datetime, timedelta
        from app.models.nurse_model import NurseShift
        from sqlalchemy import select

        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id

        # Normalize start_time and end_time to be timezone-naive
        if data.start_time.tzinfo is not None:
            data.start_time = data.start_time.replace(tzinfo=None)
        if data.end_time.tzinfo is not None:
            data.end_time = data.end_time.replace(tzinfo=None)

        # 2. Start Time Should not be Greater Than End Time
        if data.start_time == data.end_time:
            raise BadRequestException("Start time cannot be equal to end time")

        # 3. It Should be Possible to Create Shift Schedule For Particular Date Range.
        target_dates = []
        is_range = False
        if data.shift_date is not None:
            target_dates = [data.shift_date]
        elif data.start_date is not None and data.end_date is not None:
            if data.start_date > data.end_date:
                raise BadRequestException("Start date must be before or equal to end date")
            is_range = True
            current_date = data.start_date
            while current_date <= data.end_date:
                target_dates.append(current_date)
                current_date += timedelta(days=1)
        else:
            raise BadRequestException("Either shift_date or both start_date and end_date must be provided")

        created_shifts = []

        def get_shift_interval(s_date, s_time, e_time):
            start_dt = datetime.combine(s_date, s_time)
            if s_time < e_time:
                end_dt = datetime.combine(s_date, e_time)
            else:
                end_dt = datetime.combine(s_date + timedelta(days=1), e_time)
            return start_dt, end_dt

        # Validate all dates and check overlaps before inserting any records
        for target_date in target_dates:
            # 1. It Should Not be Possible to Create Nurse Shift For Past Dates.
            if target_date < date.today():
                raise BadRequestException(f"Cannot create shift for past date {target_date}")

            # 4. It Should not be Possible to Create Shift For Same Time Slot Twice.
            overlap_query = select(NurseShift).where(
                NurseShift.nurse_id == nurse_id,
                NurseShift.shift_date.in_([
                    target_date - timedelta(days=1),
                    target_date,
                    target_date + timedelta(days=1)
                ])
            )
            res = await self.db.execute(overlap_query)
            existing_shifts = res.scalars().all()
            
            new_start_dt, new_end_dt = get_shift_interval(target_date, data.start_time, data.end_time)
            
            for existing in existing_shifts:
                ex_start_dt, ex_end_dt = get_shift_interval(existing.shift_date, existing.start_time, existing.end_time)
                if new_start_dt < ex_end_dt and ex_start_dt < new_end_dt:
                    raise BadRequestException(
                        f"Shift overlaps with an existing shift on {target_date}"
                    )

        # Create all shifts
        for target_date in target_dates:
            # Calculate dynamic status automatically using datetime comparison
            now_dt = datetime.now()
            shift_start_dt, shift_end_dt = get_shift_interval(target_date, data.start_time, data.end_time)
            
            if now_dt < shift_start_dt:
                status = "Scheduled"
            elif shift_start_dt <= now_dt <= shift_end_dt:
                status = "Active"
            else:
                status = "Completed"

            shift = NurseShift(
                nurse_id=nurse_id,
                shift_name=data.shift_name,
                shift_date=target_date,
                start_time=data.start_time,
                end_time=data.end_time,
                status=status,
                notes=data.notes
            )
            shift = await self.shift_repo.create(shift)
            await self.audit_repo.create(
                "create", "nurses", user_id=user_id, resource_id=str(shift.id)
            )
            created_shifts.append(shift)

        if is_range:
            return [NurseShiftResponse.model_validate(s) for s in created_shifts]
        return NurseShiftResponse.model_validate(created_shifts[0])

    async def update_shift(
        self,
        nurse_id: int,
        shift_id: int,
        data: NurseShiftUpdate,
        user_id: int,
    ) -> NurseShiftResponse:
        from datetime import date, datetime
        from app.models.nurse_model import NurseShift
        from sqlalchemy import select

        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id
        shift = await self.shift_repo.get_by_id_for_nurse(shift_id, nurse_id)
        if not shift:
            raise NotFoundException("Shift not found")

        # Normalize start_time and end_time to be timezone-naive
        if data.start_time is not None and data.start_time.tzinfo is not None:
            data.start_time = data.start_time.replace(tzinfo=None)
        if data.end_time is not None and data.end_time.tzinfo is not None:
            data.end_time = data.end_time.replace(tzinfo=None)

        # Create copies of values to check updated constraints
        dump = data.model_dump(exclude_unset=True)
        new_start_time = dump.get("start_time", shift.start_time)
        new_end_time = dump.get("end_time", shift.end_time)
        new_shift_date = dump.get("shift_date", shift.shift_date)

        # Ensure any retrieved existing database/model times are also naive
        if hasattr(new_start_time, "tzinfo") and new_start_time.tzinfo is not None:
            new_start_time = new_start_time.replace(tzinfo=None)
        if hasattr(new_end_time, "tzinfo") and new_end_time.tzinfo is not None:
            new_end_time = new_end_time.replace(tzinfo=None)

        # 1. Past Date Validation
        if new_shift_date < date.today():
            raise BadRequestException("Cannot update shift to a past date")

        # 2. Time Ordering
        if new_start_time == new_end_time:
            raise BadRequestException("Start time cannot be equal to end time")

        # 4. Overlap Check
        overlap_query = select(NurseShift).where(
            NurseShift.nurse_id == nurse_id,
            NurseShift.shift_date.in_([
                new_shift_date - timedelta(days=1),
                new_shift_date,
                new_shift_date + timedelta(days=1)
            ]),
            NurseShift.id != shift_id
        )
        res = await self.db.execute(overlap_query)
        existing_shifts = res.scalars().all()

        def get_shift_interval(s_date, s_time, e_time):
            start_dt = datetime.combine(s_date, s_time)
            if s_time < e_time:
                end_dt = datetime.combine(s_date, e_time)
            else:
                end_dt = datetime.combine(s_date + timedelta(days=1), e_time)
            return start_dt, end_dt

        new_start_dt, new_end_dt = get_shift_interval(new_shift_date, new_start_time, new_end_time)

        for existing in existing_shifts:
            ex_start_dt, ex_end_dt = get_shift_interval(existing.shift_date, existing.start_time, existing.end_time)
            if new_start_dt < ex_end_dt and ex_start_dt < new_end_dt:
                raise BadRequestException("Shift overlaps with another existing shift")

        # Apply update
        for key, value in dump.items():
            setattr(shift, key, value)

        # 5. Status updates automatically
        now_dt = datetime.now()
        shift_start_dt, shift_end_dt = get_shift_interval(new_shift_date, new_start_time, new_end_time)

        if now_dt < shift_start_dt:
            shift.status = "Scheduled"
        elif shift_start_dt <= now_dt <= shift_end_dt:
            shift.status = "Active"
        else:
            shift.status = "Completed"

        shift = await self.shift_repo.update(shift)
        await self.audit_repo.create(
            "update", "nurses", user_id=user_id, resource_id=str(shift.id)
        )
        return NurseShiftResponse.model_validate(shift)

    async def create_attendance(
        self, nurse_id: int, data: NurseAttendanceCreate, user_id: int
    ) -> NurseAttendanceResponse:
        from datetime import datetime, date, time
        from app.models.nurse_model import NurseShift, NurseAttendance
        from sqlalchemy import select

        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id

        # 1. Use server-side current IST date and time so UTC-hosted servers return local IST time
        now_ist = get_now_ist()
        await self.auto_checkout_overdue_attendance(nurse_id, now=now_ist)
        today = now_ist.date()
        current_time = now_ist.time()
        day_of_week = today.weekday()

        # 2. Resolve schedule for today: First check StaffSchedule, fallback to NurseShift
        shift_start_time = None
        shift_end_time = None

        from app.models.staff_model import Staff, StaffSchedule
        from app.models.user_model import User

        # Find linked staff record
        user = await self.db.get(User, nurse.user_id)
        staff = None
        if user and user.email:
            staff_stmt = select(Staff).where(
                Staff.email == user.email,
                Staff.is_deleted.is_(False),
            )
            res = await self.db.execute(staff_stmt)
            staff = res.scalar_one_or_none()

        if not staff and nurse.nurse_code:
            staff_stmt = select(Staff).where(
                Staff.staff_code == nurse.nurse_code,
                Staff.is_deleted.is_(False),
            )
            res = await self.db.execute(staff_stmt)
            staff = res.scalar_one_or_none()

        if staff:
            sched_stmt = (
                select(StaffSchedule)
                .where(
                    StaffSchedule.staff_id == staff.id,
                    StaffSchedule.day_of_week == day_of_week,
                    StaffSchedule.is_active.is_(True),
                )
                .order_by(StaffSchedule.start_time)
            )
            res = await self.db.execute(sched_stmt)
            schedules = res.scalars().all()
            if schedules:
                best_schedule = schedules[0]
                for s in schedules:
                    if s.start_time <= current_time <= s.end_time:
                        best_schedule = s
                        break
                shift_start_time = best_schedule.start_time
                shift_end_time = best_schedule.end_time

        # Fallback to NurseShift if not found in StaffSchedule
        if not shift_start_time or not shift_end_time:
            shift_query = select(NurseShift).where(
                NurseShift.nurse_id == nurse_id,
                NurseShift.shift_date == today
            )
            res = await self.db.execute(shift_query)
            shift = res.scalar_one_or_none()
            if shift:
                shift_start_time = shift.start_time
                shift_end_time = shift.end_time

        if not shift_start_time or not shift_end_time:
            raise BadRequestException("No active schedule found for today")

        # Status Helper Logic
        def calculate_status(check_in: time | None, check_out: time | None) -> str:
            if check_out is not None:
                if check_out < shift_end_time:
                    return "Early Departure"
                elif check_out > shift_end_time:
                    return "Late Departure"
                else:
                    return "On Time"
            if check_in is not None:
                if check_in < shift_start_time:
                    return "Early Arrival"
                elif check_in > shift_start_time:
                    return "Late"
                else:
                    return "On Time"
            return "Absent"

        # Fetch today's attendance record
        existing = await self.attendance_repo.get_by_date(nurse_id, today)

        if data.action == "check_in":
            # Check-in flow
            if existing and existing.check_in_time is not None:
                raise BadRequestException("Check-in has already been marked for today")
            
            status = calculate_status(current_time, None)
            
            if existing:
                existing.check_in_time = current_time
                existing.status = status
                if data.notes is not None:
                    existing.notes = data.notes
                attendance = await self.attendance_repo.update(existing)
                action = "update"
            else:
                attendance = NurseAttendance(
                    nurse_id=nurse_id,
                    attendance_date=today,
                    check_in_time=current_time,
                    check_out_time=None,
                    status=status,
                    notes=data.notes
                )
                attendance = await self.attendance_repo.create(attendance)
                action = "create"
        elif data.action == "check_out":
            # Check-out flow
            if not existing or existing.check_in_time is None:
                raise BadRequestException("Check-in must be marked before check-out")
            if existing.check_out_time is not None:
                raise BadRequestException("Check-out has already been marked for today")

            # Validate check-out time is greater than check-in time
            if current_time <= existing.check_in_time:
                raise BadRequestException("Check-out time must be greater than check-in time")

            status = calculate_status(existing.check_in_time, current_time)
            existing.check_out_time = current_time
            existing.status = status
            if data.notes is not None:
                existing.notes = data.notes

            attendance = await self.attendance_repo.update(existing)
            action = "update"
        else:
            raise BadRequestException("Invalid action")

        await self.audit_repo.create(
            action, "nurses", user_id=user_id, resource_id=str(attendance.id)
        )
        from app.services.sync.change_capture import SyncChangeCaptureService
        await SyncChangeCaptureService.emit_change(
            self.db,
            hospital_id=getattr(nurse, "hospital_id", None) or getattr(user, "hospital_id", None),
            entity_type="nurse_attendance",
            entity_id=attendance.id,
            operation_type="ONLINE_ATTENDANCE",
            payload={
                "id": attendance.id,
                "nurse_id": attendance.nurse_id,
                "attendance_date": attendance.attendance_date.isoformat() if attendance.attendance_date else None,
                "status": attendance.status,
            },
        )
        return NurseAttendanceResponse.model_validate(attendance)

    async def auto_checkout_overdue_attendance(
        self, nurse_id: int | None = None, now: datetime | None = None
    ) -> int:
        now_ist = now or get_now_ist()
        if now_ist.tzinfo is not None:
            now_ist = now_ist.replace(tzinfo=None)
        open_rows = await self.attendance_repo.list_open_checked_in(nurse_id)
        closed = 0
        for attendance in open_rows:
            bounds = await self._resolve_shift_times(
                attendance.nurse_id,
                attendance.attendance_date,
                attendance.check_in_time,
            )
            if bounds is None:
                continue
            start_time, end_time = bounds
            if not apply_auto_checkout(attendance, start_time, end_time, now_ist):
                continue
            await self.attendance_repo.update(attendance)
            await self.audit_repo.create(
                "update",
                "nurses",
                user_id=None,
                resource_id=str(attendance.id),
                details="Automatic check-out one hour after scheduled shift end",
            )
            closed += 1
        return closed

    async def _resolve_shift_times(
        self, nurse_id: int, on_date: date, at_time: time | None
    ) -> tuple[time, time] | None:
        """Same schedule choice as check-in: staff schedule for that weekday, else the nurse shift."""
        from sqlalchemy import select

        from app.models.nurse_model import NurseShift
        from app.models.staff_model import Staff, StaffSchedule
        from app.models.user_model import User

        if at_time is None:
            return None

        nurse = await self.db.get(Nurse, nurse_id)
        if nurse is None:
            return None

        user = await self.db.get(User, nurse.user_id)
        staff = None
        if user and user.email:
            staff_stmt = select(Staff).where(
                Staff.email == user.email,
                Staff.is_deleted.is_(False),
            )
            staff = (await self.db.execute(staff_stmt)).scalar_one_or_none()

        if not staff and nurse.nurse_code:
            staff_stmt = select(Staff).where(
                Staff.staff_code == nurse.nurse_code,
                Staff.is_deleted.is_(False),
            )
            staff = (await self.db.execute(staff_stmt)).scalar_one_or_none()

        if staff:
            sched_stmt = (
                select(StaffSchedule)
                .where(
                    StaffSchedule.staff_id == staff.id,
                    StaffSchedule.day_of_week == on_date.weekday(),
                    StaffSchedule.is_active.is_(True),
                )
                .order_by(StaffSchedule.start_time)
            )
            schedules = (await self.db.execute(sched_stmt)).scalars().all()
            if schedules:
                best_schedule = schedules[0]
                for schedule in schedules:
                    if schedule.start_time <= at_time <= schedule.end_time:
                        best_schedule = schedule
                        break
                return best_schedule.start_time, best_schedule.end_time

        shift = (
            await self.db.execute(
                select(NurseShift).where(
                    NurseShift.nurse_id == nurse_id,
                    NurseShift.shift_date == on_date,
                )
            )
        ).scalar_one_or_none()
        if shift and shift.start_time and shift.end_time:
            return shift.start_time, shift.end_time
        return None

    async def list_attendance(
        self,
        nurse_id: int,
        page: int = 1,
        size: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
        sort_by: str = "attendance_date",
        sort_order: str = "desc",
    ):
        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id
        await self.auto_checkout_overdue_attendance(nurse_id)
        skip = (page - 1) * size
        items = await self.attendance_repo.list_by_nurse(
            nurse_id=nurse_id,
            skip=skip,
            limit=size,
            start_date=start_date,
            end_date=end_date,
            status=status,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        total = await self.attendance_repo.count_by_nurse(
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            status=status,
        )
        return build_paginated_result(
            [NurseAttendanceResponse.model_validate(item) for item in items],
            total,
            page,
            size,
        )

    async def _validate_shift(self, nurse_id: int, shift_id: int | None) -> None:
        if shift_id is None:
            return
        shift = await self.shift_repo.get_by_id(shift_id)
        if not shift or shift.nurse_id != nurse_id:
            raise NotFoundException(f"Shift with ID {shift_id} not found for this nurse")

    async def _enrich_handover_note_response(
        self,
        note: NurseHandoverNote,
        incoming_nurse=None,
        patient=None,
        current_nurse=None,
        staff_schedule=None,
    ) -> NurseHandoverNoteResponse:
        import json
        from sqlalchemy import select
        from app.models.patient_model import Patient
        from app.models.nurse_model import Nurse
        from app.models.user_model import User

        resp_dict = NurseHandoverNoteResponse.model_validate(note).model_dump()

        if staff_schedule is not None:
            resp_dict["staff_schedule"] = StaffScheduleResponse.model_validate(staff_schedule)
            resp_dict["staff_id"] = getattr(staff_schedule, "staff_id", None)
        elif getattr(note, "staff_schedule_id", None) is not None and not resp_dict.get("staff_schedule"):
            inst_dict = getattr(note, "__dict__", None)
            if isinstance(inst_dict, dict) and "_sa_instance_state" in inst_dict:
                sched = inst_dict.get("staff_schedule")
            else:
                sched = getattr(note, "staff_schedule", None)
            if sched is None:
                sched = await self._get_staff_schedule_by_id(note.staff_schedule_id)
            if sched is not None:
                resp_dict["staff_schedule"] = StaffScheduleResponse.model_validate(sched)
                resp_dict["staff_id"] = getattr(sched, "staff_id", None)
        elif resp_dict.get("staff_id") is None and current_nurse is not None:
            staff = await self._resolve_staff_for_nurse(current_nurse)
            if staff is not None:
                resp_dict["staff_id"] = staff.id

        # 1. Outgoing Nurse Name
        if not resp_dict.get("outgoing_nurse_name"):
            creator_nurse_id = note.nurse_id
            if creator_nurse_id:
                stmt = select(User.full_name).join(Nurse, Nurse.user_id == User.id).where(Nurse.id == creator_nurse_id)
                res = await self.db.execute(stmt)
                name = res.scalar_one_or_none()
                if name:
                    resp_dict["outgoing_nurse_name"] = name

        # 2. Incoming Nurse Name
        inc_id = resp_dict.get("incoming_nurse_id")
        if not resp_dict.get("incoming_nurse_name") and inc_id:
            stmt = select(User.full_name).join(Nurse, Nurse.user_id == User.id).where(Nurse.id == inc_id)
            res = await self.db.execute(stmt)
            name = res.scalar_one_or_none()
            if name:
                resp_dict["incoming_nurse_name"] = name

        # 3. Patient Name
        pat_id = resp_dict.get("patient_id")
        if not resp_dict.get("patient_name") and pat_id:
            stmt = select(Patient.first_name, Patient.last_name).where(Patient.id == pat_id)
            res = await self.db.execute(stmt)
            row = res.first()
            if row:
                resp_dict["patient_name"] = f"{row[0]} {row[1]}"

        return NurseHandoverNoteResponse(**resp_dict)

    async def _ensure_checked_out_for_handover(self, nurse_id: int, handover_date: date) -> None:
        """Ensure handover_date is not in the past (IST) and the nurse has a completed check-out."""
        now_ist = get_now_ist()
        today_ist = now_ist.date()
        if handover_date < today_ist:
            raise BadRequestException("Handover date cannot be in the past")

        await self.auto_checkout_overdue_attendance(nurse_id, now=now_ist)

        attendance = await self.attendance_repo.get_by_date(nurse_id, handover_date)
        if attendance is not None:
            if attendance.check_out_time is None:
                raise BadRequestException("Handover note can only be created after check-out")
            return

        if handover_date == today_ist + timedelta(days=1):
            today_attendance = await self.attendance_repo.get_by_date(nurse_id, today_ist)
            if today_attendance is not None:
                if today_attendance.check_out_time is None:
                    raise BadRequestException("Handover note can only be created after check-out")
                return

        prev_date = handover_date - timedelta(days=1)
        prev_attendance = await self.attendance_repo.get_by_date(nurse_id, prev_date)
        if prev_attendance is not None:
            if prev_attendance.check_out_time is None:
                raise BadRequestException("Handover note can only be created after check-out")
            crossed_midnight = (
                prev_attendance.check_in_time is not None
                and prev_attendance.check_out_time < prev_attendance.check_in_time
            )
            if crossed_midnight:
                return
            shift_bounds = await self._resolve_shift_times(
                nurse_id,
                prev_attendance.attendance_date,
                prev_attendance.check_in_time,
            )
            if shift_bounds is not None and shift_bounds[0] >= shift_bounds[1]:
                return

        raise BadRequestException("Handover note can only be created after check-out")

    async def create_handover_note(
        self,
        nurse_id: int,
        data: NurseHandoverNoteCreate,
        user_id: int,
        hospital_id: int | None = None,
    ) -> NurseHandoverNoteResponse:
        import json
        from sqlalchemy import select
        from app.models.patient_model import Patient

        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        nurse_id = nurse.id
        calling_nurse = await self.repo.get_by_user_id(user_id)
        if calling_nurse and calling_nurse.id != nurse_id:
            raise ForbiddenException("Cannot create handover note on behalf of another nurse")

        validated_schedule = None
        if data.staff_schedule_id is not None:
            validated_schedule = await self._validate_staff_schedule(nurse, data.staff_schedule_id)
        if data.shift_id is not None:
            await self._validate_shift(nurse_id, data.shift_id)

        # 1 & 2. Validate handover date (IST) and ensure nurse completed check-out
        await self._ensure_checked_out_for_handover(nurse_id, data.handover_date)

        first_incoming_nurse_id = None
        first_patient_id = None
        first_pending_tasks = None
        first_incoming_nurse_obj = None
        first_patient_obj = None

        # Validate patient handovers if provided
        if data.patient_handovers:
            for idx, item in enumerate(data.patient_handovers):
                inc = await self._get_nurse_or_raise(
                    item.incoming_nurse_id, hospital_id=nurse.hospital_id
                )
                if inc.id == nurse_id:
                    raise BadRequestException("Incoming nurse cannot be the same as outgoing nurse")
                item.incoming_nurse_id = inc.id
                if nurse.hospital_id is not None and inc.hospital_id != nurse.hospital_id:
                    raise ForbiddenException("Cross-tenant incoming nurse assignment is prohibited")

                stmt = select(Patient).where(
                    Patient.id == item.patient_id,
                    Patient.is_deleted.is_(False),
                )
                res = await self.db.execute(stmt)
                pt = res.scalar_one_or_none()
                if not pt:
                    raise NotFoundException(f"Patient with ID {item.patient_id} not found")
                if nurse.hospital_id is not None and pt.hospital_id != nurse.hospital_id:
                    raise ForbiddenException(f"Patient with ID {item.patient_id} belongs to a different hospital")

                if idx == 0:
                    first_incoming_nurse_id = item.incoming_nurse_id
                    first_incoming_nurse_obj = inc
                    first_patient_id = item.patient_id
                    first_patient_obj = pt
                    if isinstance(item.pending_tasks, list):
                        first_pending_tasks = ", ".join(item.pending_tasks)
                    elif isinstance(item.pending_tasks, str):
                        first_pending_tasks = item.pending_tasks.strip()

        patient_updates_json = None
        if data.patient_handovers:
            patient_updates_json = json.dumps([item.model_dump() for item in data.patient_handovers])

        dump_data = data.model_dump(exclude={"patient_handovers"})
        dump_data["incoming_nurse_id"] = first_incoming_nurse_id
        dump_data["patient_id"] = first_patient_id
        dump_data["pending_tasks"] = first_pending_tasks
        if patient_updates_json:
            dump_data["patient_updates"] = patient_updates_json

        note = NurseHandoverNote(
            nurse_id=nurse_id,
            status="Pending",
            **dump_data
        )
        note = await self.handover_repo.create(note)

        await self.audit_repo.create(
            action="HANDOVER_CREATED",
            resource="nurse_handover_notes",
            user_id=user_id,
            resource_id=str(note.id),
            hospital_id=nurse.hospital_id,
            details=json.dumps({
                "action": "CREATED",
                "nurse_id": nurse_id,
                "nurse_code": nurse.nurse_code,
                "status_after": note.status,
                "summary": note.summary,
                "staff_schedule_id": note.staff_schedule_id,
                "staff_id": getattr(validated_schedule, "staff_id", None) if validated_schedule else None,
                "shift_id": note.shift_id,
                "incoming_nurse_id": first_incoming_nurse_id,
                "patient_id": first_patient_id,
                "patient_count": len(data.patient_handovers) if data.patient_handovers else 0,
            }),
        )
        return await self._enrich_handover_note_response(
            note,
            incoming_nurse=first_incoming_nurse_obj,
            patient=first_patient_obj,
            current_nurse=nurse,
            staff_schedule=validated_schedule,
        )

    async def list_handover_notes(
        self,
        nurse_id: int,
        page: int = 1,
        size: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
        shift_id: int | None = None,
        staff_schedule_id: int | None = None,
        sort_by: str = "handover_date",
        sort_order: str = "desc",
        hospital_id: int | None = None,
    ):
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        nurse_id = nurse.id
        skip = (page - 1) * size
        items = await self.handover_repo.list_by_nurse(
            nurse_id=nurse_id,
            skip=skip,
            limit=size,
            start_date=start_date,
            end_date=end_date,
            status=status,
            shift_id=shift_id,
            staff_schedule_id=staff_schedule_id,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        total = await self.handover_repo.count_by_nurse(
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            status=status,
            shift_id=shift_id,
            staff_schedule_id=staff_schedule_id,
        )
        return build_paginated_result(
            [NurseHandoverNoteResponse.model_validate(item) for item in items],
            total,
            page,
            size,
        )

    async def get_handover_note(
        self,
        nurse_id: int | None,
        note_id: int,
        current_user: User | None = None,
        hospital_id: int | None = None,
    ) -> NurseHandoverNoteResponse:
        note = await self.handover_repo.get_by_id_scoped(note_id)
        if not note:
            raise NotFoundException("Handover note not found")

        if nurse_id is not None:
            resolved_nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
            if note.nurse_id != resolved_nurse.id:
                raise NotFoundException("Handover note not found for this nurse")

        if hospital_id is not None and note.nurse and note.nurse.hospital_id is not None:
            if note.nurse.hospital_id != hospital_id:
                raise ForbiddenException("Access denied: Tenant hospital mismatch")

        return await self._enrich_handover_note_response(
            note, current_nurse=nurse, staff_schedule=updated_schedule
        )

    async def update_handover_note(
        self,
        nurse_id: int,
        note_id: int,
        data: NurseHandoverNoteUpdate,
        user_id: int,
        hospital_id: int | None = None,
    ) -> NurseHandoverNoteResponse:
        import json
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        nurse_id = nurse.id
        note = await self.handover_repo.get_by_id(note_id, nurse_id)
        if not note:
            raise NotFoundException("Handover note not found")
        update_data = data.model_dump(exclude_unset=True)
        updated_schedule = None
        if "staff_schedule_id" in update_data and update_data["staff_schedule_id"] is not None:
            updated_schedule = await self._validate_staff_schedule(nurse, update_data["staff_schedule_id"])
        if "shift_id" in update_data and update_data["shift_id"] is not None:
            await self._validate_shift(nurse_id, update_data["shift_id"])
        if "patient_handovers" in update_data:
            handovers = update_data.pop("patient_handovers")
            if handovers is not None:
                update_data["patient_updates"] = json.dumps(
                    [item.model_dump() if hasattr(item, "model_dump") else item for item in handovers]
                )
                if len(handovers) > 0:
                    first_h = handovers[0]
                    first_inc = getattr(first_h, "incoming_nurse_id", None) or (first_h.get("incoming_nurse_id") if isinstance(first_h, dict) else None)
                    first_pat = getattr(first_h, "patient_id", None) or (first_h.get("patient_id") if isinstance(first_h, dict) else None)
                    first_tasks = getattr(first_h, "pending_tasks", None) or (first_h.get("pending_tasks") if isinstance(first_h, dict) else None)
                    if first_inc:
                        update_data["incoming_nurse_id"] = first_inc
                    if first_pat:
                        update_data["patient_id"] = first_pat
                    if first_tasks:
                        update_data["pending_tasks"] = ", ".join(first_tasks) if isinstance(first_tasks, list) else str(first_tasks)
        for key, value in update_data.items():
            setattr(note, key, value)
        note = await self.handover_repo.update(note)
        await self.audit_repo.create(
            "update", "nurses", user_id=user_id, resource_id=str(note.id)
        )
        return await self._enrich_handover_note_response(
            note, current_nurse=nurse, staff_schedule=updated_schedule
        )

    async def action_handover_note(
        self,
        nurse_id: int,
        note_id: int,
        data: NurseHandoverActionRequest,
        current_user: User,
        hospital_id: int | None = None,
    ) -> NurseHandoverNoteResponse:
        import json
        from app.core.constants import UserRole

        role_name = (current_user.role.name if current_user.role else "").lower()
        is_admin = role_name in ("super admin", "super_admin", "admin", "hospital admin", "hospital_admin")

        # 1. Identify acting nurse and verify identity (do not trust path nurse_id alone)
        acting_nurse = await self.repo.get_by_user_id(current_user.id)
        if not is_admin:
            if not acting_nurse:
                raise ForbiddenException("Authenticated user is not a registered nurse")
            target_nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
            if acting_nurse.id != target_nurse.id:
                raise ForbiddenException("Cannot perform action on behalf of another nurse")
        else:
            if acting_nurse is None:
                acting_nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)

        # 2. Retrieve handover note
        note = await self.handover_repo.get_by_id_scoped(note_id)
        if not note:
            raise NotFoundException("Handover note not found")

        # 3. Tenant / hospital isolation check
        creator_nurse = note.nurse
        if hospital_id is not None:
            if creator_nurse and creator_nurse.hospital_id != hospital_id:
                raise NotFoundException("Handover note not found")
            if acting_nurse and acting_nurse.hospital_id != hospital_id:
                raise ForbiddenException("Cross-tenant nurse action is prohibited")

        # 4. Outgoing creator cannot accept or reject their own handover note
        if acting_nurse and acting_nurse.id == note.nurse_id:
            raise BadRequestException("Creator cannot accept or reject their own handover note")

        # 5. Validate status transitions & duplicate actions
        if note.status == "Accepted":
            raise BadRequestException("Handover note is already accepted")
        elif note.status == "Rejected":
            raise BadRequestException("Handover note is already rejected")
        elif note.status not in ("Pending", "Active"):
            raise BadRequestException(f"Cannot perform action on handover note with status '{note.status}'")

        # 6. Rejection reason validation
        action = data.action.upper()
        if action == "REJECT":
            if not data.rejection_reason or not data.rejection_reason.strip():
                raise BadRequestException("Rejection reason is required when rejecting a handover")

        status_before = note.status
        new_status = "Accepted" if action == "ACCEPT" else "Rejected"
        note.status = new_status

        # 7. Atomically save status and audit log
        note = await self.handover_repo.update(note)

        audit_details = {
            "action": action,
            "acting_nurse_id": acting_nurse.id if acting_nurse else None,
            "acting_nurse_code": acting_nurse.nurse_code if acting_nurse else None,
            "acting_nurse_name": current_user.full_name,
            "status_before": status_before,
            "status_after": new_status,
            "remarks": data.remarks,
            "rejection_reason": data.rejection_reason if action == "REJECT" else None,
        }

        await self.audit_repo.create(
            action=f"HANDOVER_{action}",
            resource="nurse_handover_notes",
            resource_id=str(note.id),
            user_id=current_user.id,
            hospital_id=hospital_id or (creator_nurse.hospital_id if creator_nurse else None),
            details=json.dumps(audit_details),
        )

        return NurseHandoverNoteResponse.model_validate(note)

    async def get_handover_history(
        self,
        nurse_id: int,
        note_id: int,
        current_user: User,
        hospital_id: int | None = None,
    ) -> NurseHandoverHistoryResponse:
        import json
        from app.core.constants import UserRole
        from app.schemas.nurse_schema import (
            NurseMiniProfile,
            HandoverHistoryActionItem,
            HandoverPatientAssignmentItem,
            NurseHandoverHistoryResponse,
        )

        role_name = (current_user.role.name if current_user.role else "").lower()
        is_admin = role_name in ("super admin", "super_admin", "admin", "hospital admin", "hospital_admin")

        # 1. Validate requesting nurse / tenant scoping
        requesting_nurse = await self.repo.get_by_user_id(current_user.id)
        if not is_admin:
            if not requesting_nurse:
                raise ForbiddenException("Authenticated user is not authorized")
            if requesting_nurse.id != nurse_id:
                raise ForbiddenException("Cannot access handover history of another nurse")

        # 2. Retrieve handover note with creator nurse & user
        note = await self.handover_repo.get_by_id_scoped(note_id)
        if not note:
            raise NotFoundException("Handover note not found")

        creator = note.nurse
        if hospital_id is not None:
            if creator and creator.hospital_id != hospital_id:
                raise NotFoundException("Handover note not found")
            if requesting_nurse and requesting_nurse.hospital_id != hospital_id:
                raise ForbiddenException("Cross-tenant access is prohibited")

        creator_nurse_id = creator.id if creator else note.nurse_id
        creator_name = (
            creator.user.full_name
            if (creator and creator.user and creator.user.full_name)
            else f"Nurse {creator_nurse_id}"
        )

        # 3. Retrieve audit logs
        logs = await self.handover_repo.get_handover_audit_logs(note_id)

        history_items: list[HandoverHistoryActionItem] = []
        has_creation_log = False
        user_nurse_cache: dict[int, int | None] = {}

        for log in logs:
            action_name = log.action.upper()
            if action_name.startswith("HANDOVER_"):
                action_name = action_name.replace("HANDOVER_", "")

            details_data = {}
            if log.details:
                try:
                    details_data = json.loads(log.details)
                except Exception:
                    details_data = {"raw": log.details}

            acting_nurse_id = None
            if log.user_id:
                if log.user_id not in user_nurse_cache:
                    n_rec = await self.repo.get_by_user_id(log.user_id)
                    user_nurse_cache[log.user_id] = n_rec.id if n_rec else None
                acting_nurse_id = user_nurse_cache.get(log.user_id)

            if acting_nurse_id is None and details_data.get("acting_nurse_id"):
                acting_nurse_id = details_data["acting_nurse_id"]

            normalized_action = "CREATED" if action_name in ("CREATE", "CREATED") else action_name
            if normalized_action == "CREATED":
                has_creation_log = True
                if acting_nurse_id is None:
                    acting_nurse_id = creator_nurse_id

            item_status = (
                details_data.get("status")
                or ("In Progress" if normalized_action == "CREATED" else (details_data.get("status_after") or note.status))
            )

            history_items.append(
                HandoverHistoryActionItem(
                    action=normalized_action,
                    patient_id=details_data.get("patient_id"),
                    performed_by=acting_nurse_id,
                    status=item_status,
                    timestamp=log.created_at,
                )
            )

        # 4. Synthesize CREATED event for legacy notes if missing
        if not has_creation_log:
            created_item = HandoverHistoryActionItem(
                action="CREATED",
                patient_id=None,
                performed_by=creator_nurse_id,
                status="In Progress",
                timestamp=note.created_at,
            )
            history_items.insert(0, created_item)

        history_items.sort(key=lambda x: x.timestamp)

        # 5. Extract patient_assignments
        patient_assignments: list[HandoverPatientAssignmentItem] = []
        raw_assignments = None
        if note.patient_updates:
            try:
                parsed = json.loads(note.patient_updates)
                if isinstance(parsed, list):
                    raw_assignments = parsed
            except Exception:
                pass

        if not raw_assignments:
            for log in logs:
                if log.details:
                    try:
                        d = json.loads(log.details)
                        if isinstance(d, dict):
                            if d.get("patient_handovers"):
                                raw_assignments = d.get("patient_handovers")
                                break
                            if d.get("patient_assignments"):
                                raw_assignments = d.get("patient_assignments")
                                break
                    except Exception:
                        pass

        if raw_assignments:
            for pa in raw_assignments:
                if isinstance(pa, dict) and pa.get("patient_id") is not None:
                    patient_assignments.append(
                        HandoverPatientAssignmentItem(
                            patient_id=pa.get("patient_id"),
                            incoming_nurse_id=pa.get("incoming_nurse_id"),
                            status=pa.get("status") or "Pending",
                        )
                    )

        return NurseHandoverHistoryResponse(
            handover_id=note.id,
            handover_date=note.handover_date,
            creator_nurse_id=creator_nurse_id,
            creator_name=creator_name,
            summary=note.summary,
            pending_tasks=note.pending_tasks,
            patient_updates=note.patient_updates,
            notes=note.notes,
            created_at=note.created_at,
            updated_at=note.updated_at,
            patient_assignments=patient_assignments,
            history=history_items,
        )

    async def list_assigned_patients(
        self,
        nurse_id: int,
        page: int = 1,
        size: int = 20,
        status: str | None = None,
        gender: str | None = None,
        blood_group: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ):
        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id
        skip = (page - 1) * size
        items = await self.assignment_repo.list_patients_by_nurse(
            nurse_id=nurse_id,
            skip=skip,
            limit=size,
            status=status,
            gender=gender,
            blood_group=blood_group,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        total = await self.assignment_repo.count_patients_by_nurse(
            nurse_id=nurse_id,
            status=status,
            gender=gender,
            blood_group=blood_group,
        )
        return build_paginated_result(
            [PatientResponse.model_validate(p) for p in items],
            total,
            page,
            size,
        )

    async def get_assigned_patient_profile(
        self, nurse_id: int, patient_id: int
    ) -> NurseAssignedPatientProfileResponse:
        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id
        patient = await self.assignment_repo.get_patient_by_id(patient_id)
        if not patient:
            raise NotFoundException("Patient not found")
        row = await self.assignment_repo.get_assigned_patient(nurse_id, patient_id)
        if not row:
            raise NotFoundException("Patient is not assigned to this nurse")
        patient, assignment = row

        is_discharged = await self.assignment_repo.is_patient_discharged(patient_id)
        assignment_status = assignment.status
        patient_status = assignment.patient_status
        if is_discharged:
            assignment_status = "Inactive"
            patient_status = "Discharged"
            if assignment.status != "Inactive" or assignment.patient_status != "Discharged":
                assignment.status = "Inactive"
                assignment.patient_status = "Discharged"
                await self.db.flush()

        return NurseAssignedPatientProfileResponse(
            id=patient.id,
            patient_code=patient.patient_code,
            first_name=patient.first_name,
            last_name=patient.last_name,
            gender=patient.gender,
            dob=patient.dob,
            blood_group=patient.blood_group,
            marital_status=patient.marital_status,
            phone=patient.phone,
            email=patient.email,
            address=patient.address,
            city=patient.city,
            state=patient.state,
            pincode=patient.pincode,
            emergency_contact_name=patient.emergency_contact_name,
            emergency_contact_number=patient.emergency_contact_number,
            medical_history=patient.medical_history,
            allergies=patient.allergies,
            diagnosis=patient.chronic_disease,
            patient_status=patient_status,
            assignment_status=assignment_status,
            status=patient.status,
            assignment_notes=assignment.notes,
            insurance_provider=patient.insurance_provider,
            insurance_number=patient.insurance_number,
            created_at=patient.created_at,
            updated_at=patient.updated_at,
        )

    async def record_patient_vitals(
        self,
        nurse_id: int,
        patient_id: int,
        data: PatientVitalCreate,
        user_id: int,
        hospital_id: int | None = None,
        current_user: Any | None = None,
    ) -> PatientVitalResponse:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant context is required.")

        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=target_hospital_id)
        nurse_id = nurse.id
        patient = await self.assignment_repo.get_patient_by_id(patient_id)
        if not patient:
            raise NotFoundException("Patient not found")
        row = await self.assignment_repo.get_assigned_patient(nurse_id, patient_id)
        if not row:
            raise NotFoundException("Patient is not assigned to this nurse")
        patient, assignment = row

        if patient.hospital_id != target_hospital_id:
            raise NotFoundException("Patient not found in this hospital context.")
        if nurse.hospital_id != patient.hospital_id:
            raise BadRequestException("Nurse and patient must belong to the same hospital.")

        assign_status_norm = (getattr(assignment, "status", None) or "").strip().lower()
        assign_patient_status_norm = (getattr(assignment, "patient_status", None) or "").strip().lower()
        patient_status_norm = (getattr(patient, "status", None) or "").strip().lower()

        if (
            assign_patient_status_norm == "discharged"
            or assign_status_norm == "discharged"
            or patient_status_norm == "discharged"
            or await self.assignment_repo.is_patient_discharged(patient_id)
        ):
            raise BadRequestException("Cannot record vitals for a discharged patient.")
        if assign_status_norm == "inactive":
            raise BadRequestException("Cannot record vitals for an inactive assignment.")

        if data.recorded_at:
            from datetime import timezone, timedelta
            ist_tz = timezone(timedelta(hours=5, minutes=30))
            now_ist = datetime.now(ist_tz)
            rec_dt = data.recorded_at
            if rec_dt.tzinfo is not None:
                rec_ist = rec_dt.astimezone(ist_tz)
            else:
                rec_ist = rec_dt.replace(tzinfo=ist_tz)

            if rec_ist < (now_ist - timedelta(minutes=2)):
                raise BadRequestException(
                    "Vital record can only be record current time and current date onwards. Past date not allowed to record vitals."
                )

        vital_data = data.model_dump()
        if "recorded_at" in vital_data and vital_data["recorded_at"] and getattr(vital_data["recorded_at"], "tzinfo", None) is not None:
            vital_data["recorded_at"] = vital_data["recorded_at"].replace(tzinfo=None)
        temp_unit = vital_data.pop("temperature_unit", "C")

        temp_val = data.temperature
        if temp_unit == "F":
            temp_val = round((data.temperature - 32.0) * 5.0 / 9.0, 2)

        vital_data["temperature"] = temp_val

        vital = PatientVital(
            nurse_id=nurse_id,
            patient_id=patient_id,
            **vital_data,
        )
        vital = await self.vital_repo.create(vital)
        await self.audit_repo.create(
            "create", "nurses", user_id=user_id, resource_id=str(vital.id)
        )
        from app.services.sync.change_capture import SyncChangeCaptureService
        await SyncChangeCaptureService.emit_change(
            self.db,
            hospital_id=target_hospital_id,
            entity_type="patient_vital",
            entity_id=vital.id,
            operation_type="ONLINE_CREATE",
            payload={
                "id": vital.id,
                "patient_id": vital.patient_id,
                "nurse_id": vital.nurse_id,
                "temperature": vital.temperature,
                "blood_pressure": vital.blood_pressure,
                "pulse_rate": vital.pulse_rate,
                "oxygen_saturation": vital.oxygen_saturation,
            },
        )

        # Check vital thresholds and trigger critical alert if breached
        await self._check_vital_thresholds_and_notify(
            patient_id=patient_id,
            temperature=vital.temperature,
            blood_pressure=vital.blood_pressure,
            pulse_rate=vital.pulse_rate,
            oxygen_saturation=vital.oxygen_saturation,
        )

        patient = await self.assignment_repo.get_patient_by_id(vital.patient_id)
        res = PatientVitalResponse.model_validate(vital)
        if patient:
            res.gender = patient.gender
            res.blood_group = patient.blood_group
        return res

    async def _check_vital_thresholds_and_notify(
        self,
        patient_id: int,
        temperature: float,
        blood_pressure: str,
        pulse_rate: int,
        oxygen_saturation: float,
    ) -> None:
        from app.core.constants import VITAL_THRESHOLDS, VitalType
        breaches = []
        
        # Parse BP systolic/diastolic
        systolic, diastolic = None, None
        if "/" in blood_pressure:
            parts = blood_pressure.split("/")
            if len(parts) == 2:
                try:
                    systolic = float(parts[0].strip())
                    diastolic = float(parts[1].strip())
                except ValueError:
                    pass

        # Check Temperature
        temp_rules = VITAL_THRESHOLDS.get(VitalType.TEMPERATURE)
        if temp_rules:
            val = temperature
            if val < temp_rules.get("min") or val > temp_rules.get("max"):
                breaches.append(f"Temperature abnormal: {val}°C (Normal: {temp_rules.get('min')}-{temp_rules.get('max')})")

        # Check Pulse Rate (HEART_RATE)
        pulse_rules = VITAL_THRESHOLDS.get(VitalType.HEART_RATE)
        if pulse_rules:
            val = pulse_rate
            if val < pulse_rules.get("min") or val > pulse_rules.get("max"):
                breaches.append(f"Pulse rate abnormal: {val} bpm (Normal: {pulse_rules.get('min')}-{pulse_rules.get('max')})")

        # Check SPO2
        spo2_rules = VITAL_THRESHOLDS.get(VitalType.SPO2)
        if spo2_rules:
            val = oxygen_saturation
            if val < spo2_rules.get("min"):
                breaches.append(f"Oxygen saturation abnormal: {val}% (Normal: >= {spo2_rules.get('min')})")

        # Check BP Systolic
        if systolic is not None:
            sys_rules = VITAL_THRESHOLDS.get(VitalType.SYSTOLIC_BP)
            if sys_rules and (systolic < sys_rules.get("min") or systolic > sys_rules.get("max")):
                breaches.append(f"Systolic BP abnormal: {systolic} mmHg (Normal: {sys_rules.get('min')}-{sys_rules.get('max')})")

        # Check BP Diastolic
        if diastolic is not None:
            dia_rules = VITAL_THRESHOLDS.get(VitalType.DIASTOLIC_BP)
            if dia_rules and (diastolic < dia_rules.get("min") or diastolic > dia_rules.get("max")):
                breaches.append(f"Diastolic BP abnormal: {diastolic} mmHg (Normal: {dia_rules.get('min')}-{dia_rules.get('max')})")

        if breaches:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).create_critical_patient_alert(
                patient_id=patient_id,
                message=f"Abnormal vitals recorded: {', '.join(breaches)}",
                reference_id=patient_id,
            )

    async def list_patient_vitals(
        self,
        patient_id: int,
        page: int = 1,
        size: int = 20,
        search: str | None = None,
        status: str | None = None,
        gender: str | None = None,
        blood_group: str | None = None,
        hospital_id: int | None = None,
        current_user: Any | None = None,
    ):
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        patient = await self.assignment_repo.get_patient_by_id(patient_id)
        if not patient:
            raise NotFoundException("Patient not found")
        if target_hospital_id is not None and patient.hospital_id != target_hospital_id:
            raise NotFoundException("Patient not found in this hospital context.")

        if gender is not None and gender.strip():
            patient_gender = (patient.gender or "").strip().lower()
            if patient_gender != gender.strip().lower():
                return build_paginated_result([], 0, page, size)

        if blood_group is not None and blood_group.strip():
            patient_bg = (patient.blood_group or "").strip().lower()
            if patient_bg != blood_group.strip().lower():
                return build_paginated_result([], 0, page, size)

        skip = (page - 1) * size
        items = await self.vital_repo.list_by_patient_id(
            patient_id, skip=skip, limit=size, search=search, status=status
        )
        total = await self.vital_repo.count_by_patient_id(
            patient_id, search=search, status=status
        )
        vital_responses = []
        for item in items:
            res = PatientVitalResponse.model_validate(item)
            res.gender = patient.gender
            res.blood_group = patient.blood_group
            vital_responses.append(res)

        return build_paginated_result(
            vital_responses,
            total,
            page,
            size,
        )

    async def get_patient_vital(
        self,
        vital_id: int,
        hospital_id: int | None = None,
        current_user: Any | None = None,
    ) -> PatientVitalResponse:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        vital = await self.vital_repo.get_by_id(vital_id)
        if not vital:
            raise NotFoundException("Vital record not found")
        patient = await self.assignment_repo.get_patient_by_id(vital.patient_id)
        if target_hospital_id is not None:
            if not patient or patient.hospital_id != target_hospital_id:
                raise NotFoundException("Vital record not found in this hospital context.")
        res = PatientVitalResponse.model_validate(vital)
        if patient:
            res.gender = patient.gender
            res.blood_group = patient.blood_group
        return res

    async def update_patient_vital(
        self,
        vital_id: int,
        data: PatientVitalUpdate,
        user_id: int,
        hospital_id: int | None = None,
        current_user: Any | None = None,
    ) -> PatientVitalResponse:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant context is required.")
        vital = await self.vital_repo.get_by_id(vital_id)
        if not vital:
            raise NotFoundException("Vital record not found")
        patient = await self.assignment_repo.get_patient_by_id(vital.patient_id)
        if not patient or patient.hospital_id != target_hospital_id:
            raise NotFoundException("Vital record not found in this hospital context.")

        if vital.patient_id and await self.assignment_repo.is_patient_discharged(vital.patient_id):
            raise BadRequestException("Cannot update vitals for a discharged patient.")

        if data.temperature is not None:
            vital.temperature = data.temperature
        if data.pulse_rate is not None:
            vital.pulse_rate = data.pulse_rate
        if data.oxygen_level is not None:
            vital.oxygen_saturation = data.oxygen_level
        if data.notes is not None:
            vital.notes = data.notes

        if data.systolic_bp is not None or data.diastolic_bp is not None:
            current_systolic, current_diastolic = 120, 80
            if "/" in vital.blood_pressure:
                parts = vital.blood_pressure.split("/")
                if len(parts) == 2:
                    try:
                        current_systolic = int(float(parts[0].strip()))
                        current_diastolic = int(float(parts[1].strip()))
                    except ValueError:
                        pass
            
            new_systolic = data.systolic_bp if data.systolic_bp is not None else current_systolic
            new_diastolic = data.diastolic_bp if data.diastolic_bp is not None else current_diastolic
            vital.blood_pressure = f"{new_systolic}/{new_diastolic}"

        vital = await self.vital_repo.update(vital)
        await self.audit_repo.create(
            "update", "nurses", user_id=user_id, resource_id=str(vital.id)
        )
        from app.services.sync.change_capture import SyncChangeCaptureService
        await SyncChangeCaptureService.emit_change(
            self.db,
            hospital_id=target_hospital_id,
            entity_type="patient_vital",
            entity_id=vital.id,
            operation_type="ONLINE_UPDATE",
            payload={
                "id": vital.id,
                "patient_id": vital.patient_id,
                "nurse_id": vital.nurse_id,
                "temperature": vital.temperature,
                "blood_pressure": vital.blood_pressure,
                "pulse_rate": vital.pulse_rate,
                "oxygen_saturation": vital.oxygen_saturation,
            },
        )

        await self._check_vital_thresholds_and_notify(
            patient_id=vital.patient_id,
            temperature=vital.temperature,
            blood_pressure=vital.blood_pressure,
            pulse_rate=vital.pulse_rate,
            oxygen_saturation=vital.oxygen_saturation,
        )

        patient = await self.assignment_repo.get_patient_by_id(vital.patient_id)
        res = PatientVitalResponse.model_validate(vital)
        if patient:
            res.gender = patient.gender
            res.blood_group = patient.blood_group
        return res

    def _nurse_lab_test_status(self, order_status: str) -> str:
        if order_status == LabOrderStatus.COMPLETED:
            return "Completed"
        return "Pending"

    def _lab_test_result_summary(self, order: TestOrder) -> str | None:
        if order.reports:
            summaries = [report.summary for report in order.reports if report.summary]
            if summaries:
                return summaries[-1]
        if order.results:
            parts = [
                f"{result.parameter_name}: {result.result_value}"
                for result in order.results
                if result.result_value
            ]
            if parts:
                return "; ".join(parts)
        return None

    def _lab_test_response(self, order: TestOrder) -> NursePatientLabTestResponse:
        lab_test = order.lab_test
        doctor = order.doctor
        department = doctor.department if doctor else None
        doctor_name = (
            f"{doctor.first_name or ''} {doctor.last_name or ''}".strip() or None
            if doctor
            else None
        )
        return NursePatientLabTestResponse(
            id=order.id,
            order_number=order.order_number,
            test_name=lab_test.test_name if lab_test else "Unknown",
            test_code=lab_test.test_code if lab_test else None,
            category=lab_test.category if lab_test else None,
            sample_type=lab_test.sample_type if lab_test else None,
            doctor_id=doctor.id if doctor else order.doctor_id,
            doctor_name=doctor_name,
            department_id=department.department_id if department else (doctor.department_id if doctor else None),
            department_name=department.department_name if department else None,
            request_date=order.ordered_at,
            status=self._nurse_lab_test_status(order.status),
            priority=order.priority,
            notes=order.notes,
            completed_at=order.completed_at,
            result_summary=self._lab_test_result_summary(order),
            created_at=order.created_at,
        )

    async def list_patient_lab_tests(
        self,
        nurse_id: int,
        patient_id: int,
        page: int = 1,
        size: int = 20,
        status: str | None = None,
        sort_by: str = "ordered_at",
        sort_order: str = "desc",
        hospital_id: int | None = None,
        current_user: Any | None = None,
    ):
        from app.core.constants import UserRole
        from app.core.dependencies import resolve_tenant_id

        target_hospital_id = (
            hospital_id
            if hospital_id is not None
            else (resolve_tenant_id(current_user) if current_user is not None else None)
        )
        if current_user is not None:
            role_name = current_user.role.name if current_user.role else ""
            if role_name != UserRole.SUPER_ADMIN and target_hospital_id is None:
                raise ForbiddenException("Valid hospital tenant context is required")

        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=target_hospital_id)
        if current_user is not None:
            role_name = current_user.role.name if current_user.role else ""
            if role_name.strip().lower() == UserRole.NURSE.lower() and nurse.user_id != current_user.id:
                raise ForbiddenException("Nurses can only view lab tests for their own assigned patients")

        nurse_id = nurse.id
        patient = await self.assignment_repo.get_patient_by_id(patient_id)
        if not patient or (
            target_hospital_id is not None and patient.hospital_id != target_hospital_id
        ):
            raise NotFoundException("Patient not found")
        assignment = await self.assignment_repo.get_assigned_patient(nurse_id, patient_id)
        if not assignment:
            raise NotFoundException("Patient is not assigned to this nurse")
        if status is not None and status not in ("Pending", "Completed"):
            raise BadRequestException("Status filter must be Pending or Completed")
        skip = (page - 1) * size
        items = await self.lab_test_repo.list_by_patient(
            patient_id=patient_id,
            skip=skip,
            limit=size,
            status=status,
            sort_by=sort_by,
            sort_order=sort_order,
            hospital_id=target_hospital_id,
        )
        total = await self.lab_test_repo.count_by_patient(
            patient_id=patient_id,
            status=status,
            hospital_id=target_hospital_id,
        )
        return build_paginated_result(
            [self._lab_test_response(item) for item in items],
            total,
            page,
            size,
        )

    async def list_daily_tasks(
        self,
        current_user: "User",
        nurse_id: int | None = None,
        task_date: date | None = None,
        page: int = 1,
        size: int = 20,
        patient_id: int | None = None,
        status: str | None = None,
        priority: str | None = None,
        sort_by: str = "priority",
        sort_order: str = "desc",
        hospital_id: int | None = None,
        search: str | None = None,
        staff_schedule_id: int | None = None,
    ):
        from app.models.nurse_model import Nurse
        from app.core.constants import UserRole
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        role_name = current_user.role.name if current_user.role else ""
        if role_name != UserRole.SUPER_ADMIN and hospital_id is None:
            raise ForbiddenException("Valid hospital tenant context is required")

        if role_name == UserRole.NURSE:
            res = await self.db.execute(
                select(Nurse).options(selectinload(Nurse.user)).where(Nurse.user_id == current_user.id)
            )
            calling_nurse = res.scalar_one_or_none()
            if not calling_nurse:
                res = await self.db.execute(
                    select(Nurse).options(selectinload(Nurse.user)).where(Nurse.id == current_user.id)
                )
                calling_nurse = res.scalar_one_or_none()
            if not calling_nurse:
                raise NotFoundException("Nurse profile not found for logged-in user")

            if nurse_id is not None and nurse_id != calling_nurse.id:
                staff = await self.repo.get_staff_for_nurse(calling_nurse) if isinstance(self.repo, NurseRepository) else None
                if not staff or staff.id != nurse_id:
                    raise ForbiddenException("Nurses can only view their own tasks")
            nurse = calling_nurse
        else:
            if nurse_id is None:
                raise BadRequestException("Nurse ID is required for non-nurse users to view tasks")
            nurse = await self._get_nurse_or_raise(
                nurse_id,
                hospital_id=hospital_id if role_name != UserRole.SUPER_ADMIN else hospital_id,
            )

        if role_name != UserRole.SUPER_ADMIN:
            if nurse.hospital_id is None or nurse.hospital_id != hospital_id:
                raise ForbiddenException("Cross-tenant access is prohibited")

        due_date = task_date or get_today_ist()
        skip = (page - 1) * size
        items = await self.task_repo.list_by_nurse(
            nurse_id=nurse.id,
            due_date=due_date,
            skip=skip,
            limit=size,
            patient_id=patient_id,
            status=status,
            priority=priority,
            sort_by=sort_by,
            sort_order=sort_order,
            search=search,
            staff_schedule_id=staff_schedule_id,
        )
        total = await self.task_repo.count_by_nurse(
            nurse_id=nurse.id,
            due_date=due_date,
            patient_id=patient_id,
            status=status,
            priority=priority,
            search=search,
            staff_schedule_id=staff_schedule_id,
        )

        # Calculate overall daily counts for the nurse/patient
        total_tasks = await self.task_repo.count_by_nurse(
            nurse_id=nurse.id,
            due_date=due_date,
            patient_id=patient_id,
            staff_schedule_id=staff_schedule_id,
        )
        pending_tasks = await self.task_repo.count_by_nurse(
            nurse_id=nurse.id,
            due_date=due_date,
            patient_id=patient_id,
            status="Pending",
            staff_schedule_id=staff_schedule_id,
        )
        completed_tasks = await self.task_repo.count_by_nurse(
            nurse_id=nurse.id,
            due_date=due_date,
            patient_id=patient_id,
            status="Completed",
            staff_schedule_id=staff_schedule_id,
        )
        delayed_tasks = await self.task_repo.count_by_nurse(
            nurse_id=nurse.id,
            due_date=due_date,
            patient_id=patient_id,
            status="Delayed",
            staff_schedule_id=staff_schedule_id,
        )

        staff = await self._resolve_staff_for_nurse(nurse)
        staff_id_val = staff.id if staff else None
        paginated = build_paginated_result(
            [self._build_task_response(item, staff_id=staff_id_val) for item in items],
            total,
            page,
            size,
        )
        return {
            "items": paginated.items,
            "total": paginated.total,
            "page": paginated.page,
            "size": paginated.size,
            "pages": paginated.pages,
            "total_tasks": total_tasks,
            "pending_tasks": pending_tasks,
            "completed_tasks": completed_tasks,
            "delayed_tasks": delayed_tasks,
        }

    async def list_all_tasks(
        self,
        current_user: "User",
        nurse_id: int | None = None,
        page: int = 1,
        size: int = 20,
        patient_id: int | None = None,
        status: str | None = None,
        priority: str | None = None,
        sort_by: str = "priority",
        sort_order: str = "desc",
        hospital_id: int | None = None,
        search: str | None = None,
        staff_schedule_id: int | None = None,
    ):
        from app.models.nurse_model import Nurse
        from app.core.constants import UserRole
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        role_name = current_user.role.name if current_user.role else ""
        base_role = (getattr(current_user.role, "base_role_type", None) or "").upper().strip() if current_user.role else ""
        is_super_admin = role_name == UserRole.SUPER_ADMIN or base_role == "SUPER_ADMIN"
        is_nurse = role_name == UserRole.NURSE or base_role == "NURSE"

        if not is_super_admin and hospital_id is None:
            raise ForbiddenException("Valid hospital tenant context is required")

        nurse = None
        if is_nurse:
            res = await self.db.execute(
                select(Nurse).options(selectinload(Nurse.user)).where(Nurse.user_id == current_user.id)
            )
            calling_nurse = res.scalar_one_or_none()
            if not calling_nurse:
                res = await self.db.execute(
                    select(Nurse).options(selectinload(Nurse.user)).where(Nurse.id == current_user.id)
                )
                calling_nurse = res.scalar_one_or_none()
            if not calling_nurse:
                raise NotFoundException("Nurse profile not found for logged-in user")

            if nurse_id is not None and nurse_id != calling_nurse.id:
                staff = await self.repo.get_staff_for_nurse(calling_nurse) if isinstance(self.repo, NurseRepository) else None
                if not staff or staff.id != nurse_id:
                    raise ForbiddenException("Nurses can only view their own tasks")
            nurse = calling_nurse
        elif nurse_id is not None:
            nurse = await self._get_nurse_or_raise(
                nurse_id,
                hospital_id=hospital_id,
            )

        if not is_super_admin and nurse is not None:
            if nurse.hospital_id is None or nurse.hospital_id != hospital_id:
                raise ForbiddenException("Cross-tenant access is prohibited")

        skip = (page - 1) * size
        target_nurse_id = nurse.id if nurse is not None else None
        extra_scope = {"hospital_id": hospital_id} if nurse is None else {}

        items = await self.task_repo.list_by_nurse(
            nurse_id=target_nurse_id,
            due_date=None,
            skip=skip,
            limit=size,
            patient_id=patient_id,
            status=status,
            priority=priority,
            sort_by=sort_by,
            sort_order=sort_order,
            search=search,
            staff_schedule_id=staff_schedule_id,
            **extra_scope,
        )
        total = await self.task_repo.count_by_nurse(
            nurse_id=target_nurse_id,
            due_date=None,
            patient_id=patient_id,
            status=status,
            priority=priority,
            search=search,
            staff_schedule_id=staff_schedule_id,
            **extra_scope,
        )
        total_tasks = await self.task_repo.count_by_nurse(
            nurse_id=target_nurse_id,
            due_date=None,
            patient_id=patient_id,
            staff_schedule_id=staff_schedule_id,
            **extra_scope,
        )
        pending_tasks = await self.task_repo.count_by_nurse(
            nurse_id=target_nurse_id,
            due_date=None,
            patient_id=patient_id,
            status="Pending",
            staff_schedule_id=staff_schedule_id,
            **extra_scope,
        )
        completed_tasks = await self.task_repo.count_by_nurse(
            nurse_id=target_nurse_id,
            due_date=None,
            patient_id=patient_id,
            status="Completed",
            staff_schedule_id=staff_schedule_id,
            **extra_scope,
        )
        delayed_tasks = await self.task_repo.count_by_nurse(
            nurse_id=target_nurse_id,
            due_date=None,
            patient_id=patient_id,
            status="Delayed",
            staff_schedule_id=staff_schedule_id,
            **extra_scope,
        )

        if nurse is not None:
            staff = await self._resolve_staff_for_nurse(nurse)
            staff_by_nurse_id = {nurse.id: staff.id} if staff else {}
        else:
            staff_by_nurse_id = {}
            nurse_ids = {item.nurse_id for item in items if getattr(item, "nurse_id", None) is not None}
            if nurse_ids and isinstance(self.repo, NurseRepository):
                nurses_res = await self.db.execute(
                    select(Nurse).options(selectinload(Nurse.user)).where(Nurse.id.in_(list(nurse_ids)))
                )
                nurses = list(nurses_res.scalars().all())
                staff_map = await self.repo.get_staff_map_for_nurses(nurses)
                staff_by_nurse_id = {nid: s.id for nid, s in staff_map.items() if s is not None}

        paginated = build_paginated_result(
            [
                self._build_task_response(item, staff_id=staff_by_nurse_id.get(item.nurse_id))
                for item in items
            ],
            total,
            page,
            size,
        )
        return {
            "items": paginated.items,
            "total": paginated.total,
            "page": paginated.page,
            "size": paginated.size,
            "pages": paginated.pages,
            "total_tasks": total_tasks,
            "pending_tasks": pending_tasks,
            "completed_tasks": completed_tasks,
            "delayed_tasks": delayed_tasks,
        }

    async def update_task_status(
        self,
        nurse_id: int,
        task_id: int,
        data: NurseTaskStatusUpdate,
        user_id: int,
        hospital_id: int | None = None,
    ) -> NurseTaskResponse:
        from app.models.patient_model import Patient

        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        nurse_id = nurse.id
        task = await self.task_repo.get_by_id(task_id, nurse_id)
        if not task:
            raise NotFoundException("Task not found")

        # If patient_id is provided and changed, validate allocation
        if data.patient_id is not None and data.patient_id != task.patient_id:
            patient = await self.db.get(Patient, data.patient_id)
            if not patient or patient.is_deleted:
                raise NotFoundException("Patient not found")
            if nurse.hospital_id is not None and patient.hospital_id != nurse.hospital_id:
                raise ForbiddenException("Cross-tenant patient assignment is prohibited")
            assignment = await self.assignment_repo.get_active_assignment(nurse_id, data.patient_id)
            if not assignment:
                raise BadRequestException("Task can only be assigned to allocated patients only")
            task.patient_id = data.patient_id

        updated_schedule = None
        if data.staff_schedule_id is not None:
            updated_schedule = await self._validate_staff_schedule(nurse, data.staff_schedule_id)
            task.staff_schedule_id = updated_schedule.id

        if data.title is not None:
            title = data.title.strip()
            if not title:
                raise BadRequestException("Task title cannot be empty")
            task.title = title

        if data.description is not None:
            task.description = data.description

        if data.due_date is not None:
            task.due_date = data.due_date

        if data.priority is not None:
            task.priority = data.priority

        if data.status is not None:
            if data.status == "Completed":
                if task.status != "Completed" or task.completed_at is None:
                    task.completed_at = utc_now()
            else:
                task.completed_at = None
            task.status = data.status

        task = await self.task_repo.update(task)
        await self.audit_repo.create(
            "update", "nurses", user_id=user_id, resource_id=str(task.id)
        )
        staff = await self._resolve_staff_for_nurse(nurse)
        return self._build_task_response(
            task,
            staff_id=staff.id if staff else None,
            staff_schedule=updated_schedule,
        )

    async def _resolve_discharged_patient_ids(self, patient_ids: list[int] | set[int]) -> set[int]:
        from app.repositories.nurse_repository import NursePatientAssignmentRepository

        if isinstance(self.assignment_repo, NursePatientAssignmentRepository):
            return await self.assignment_repo.get_discharged_patient_ids(patient_ids)
        return set()

    @staticmethod
    def _is_patient_record_active(patient: Any) -> bool:
        raw_status = (getattr(patient, "status", "active") or "active").strip().lower()
        return raw_status == "active"

    @classmethod
    def _build_assigned_patient_status_item(
        cls, patient: Any, assignment: Any, discharged_pids: set[int]
    ) -> NurseAssignedPatientStatusResponse:
        patient_active = cls._is_patient_record_active(patient)
        is_discharged = (
            patient.id in discharged_pids
            or (getattr(patient, "status", "") or "").strip().lower() == "discharged"
            or (getattr(assignment, "patient_status", "") or "").strip().lower() == "discharged"
        )
        assignment_active = (getattr(assignment, "status", "") or "").strip().lower() == "active"
        is_active = bool(patient_active and assignment_active and not is_discharged)

        return NurseAssignedPatientStatusResponse(
            patient_id=patient.id,
            patient_code=patient.patient_code,
            first_name=patient.first_name,
            last_name=patient.last_name,
            status="active" if is_active else "inactive",
            is_active=is_active,
            patient_status="Discharged" if is_discharged else assignment.patient_status,
            assignment_status=assignment.status if is_active else "Inactive",
            notes=assignment.notes,
            updated_at=assignment.updated_at,
        )

    @staticmethod
    def _build_bed_count_query(hospital_id: int | None, status: str | None = None):
        from sqlalchemy import func, select
        from app.models.bed_allocation_model import Bed

        query = select(func.count(Bed.id))
        if status is not None:
            query = query.where(func.lower(func.trim(Bed.status)) == status.strip().lower())
        if hospital_id is not None:
            query = query.where(Bed.hospital_id == hospital_id)
        return query

    async def list_assigned_patient_statuses(
        self,
        nurse_id: int,
        page: int = 1,
        size: int = 20,
        assignment_status: str | None = None,
        patient_status: str | None = None,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
    ):
        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id
        skip = (page - 1) * size
        rows = await self.assignment_repo.list_patient_statuses_by_nurse(
            nurse_id=nurse_id,
            skip=skip,
            limit=size,
            assignment_status=assignment_status,
            patient_status=patient_status,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        total = await self.assignment_repo.count_patient_statuses_by_nurse(
            nurse_id=nurse_id,
            assignment_status=assignment_status,
            patient_status=patient_status,
        )
        discharged_pids = await self._resolve_discharged_patient_ids([patient.id for patient, _ in rows])
        return build_paginated_result(
            [
                self._build_assigned_patient_status_item(patient, assignment, discharged_pids)
                for patient, assignment in rows
            ],
            total,
            page,
            size,
        )

    async def list_notifications(
        self,
        nurse_id: int,
        page: int = 1,
        size: int = 20,
        status: str = "Active",
        notification_type: str | None = None,
        priority: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ):
        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id
        skip = (page - 1) * size
        items = await self.notification_repo.list_by_nurse(
            nurse_id=nurse_id,
            skip=skip,
            limit=size,
            status=status,
            notification_type=notification_type,
            priority=priority,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        total = await self.notification_repo.count_by_nurse(
            nurse_id=nurse_id,
            status=status,
            notification_type=notification_type,
            priority=priority,
        )
        return build_paginated_result(
            [NurseNotificationResponse.model_validate(item) for item in items],
            total,
            page,
            size,
        )

    async def list_prescriptions(self, patient_id: int | None = None, hospital_id: int | None = None):
        from sqlalchemy import select
        from app.models.nurse_model import NursePrescription
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        import json

        query = select(NursePrescription, Patient, Doctor).outerjoin(
            Patient, NursePrescription.patient_id == Patient.id
        ).outerjoin(
            Doctor, NursePrescription.doctor_id == Doctor.id
        )
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)
        if patient_id is not None:
            query = query.where(NursePrescription.patient_id == patient_id)
        
        result = await self.db.execute(query.order_by(NursePrescription.id.desc()))
        rows = result.all()
        
        prescriptions = []
        for presc, patient, doctor in rows:
            try:
                time_of_day = json.loads(presc.time_of_day) if presc.time_of_day else []
            except Exception:
                time_of_day = []
            try:
                times = json.loads(presc.times) if presc.times else {}
            except Exception:
                times = {}

            p_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Unknown Patient"
            p_code = patient.patient_code if patient and patient.patient_code else (f"P-100{presc.patient_id}" if presc.patient_id else "N/A")
            d_name = f"{doctor.first_name} {doctor.last_name}".strip() if doctor else "Unknown Doctor"
            d_code = doctor.doctor_code if doctor and doctor.doctor_code else (f"DOC-20{presc.doctor_id}" if presc.doctor_id else "N/A")

            prescriptions.append({
                "medication_id": f"MED-10{presc.id}",
                "id": presc.id,
                "patient_id": p_code,
                "patient_db_id": presc.patient_id,
                "patient_name": p_name,
                "doctor_id": d_code,
                "doctor_db_id": presc.doctor_id,
                "doctor_name": d_name,
                "medicine_name": presc.medicine_name,
                "dosage": presc.dosage,
                "frequency": presc.frequency,
                "start_date": presc.start_date.isoformat() if hasattr(presc.start_date, "isoformat") else str(presc.start_date),
                "end_date": presc.end_date.isoformat() if hasattr(presc.end_date, "isoformat") else str(presc.end_date),
                "meal_timing": presc.meal_timing,
                "time_of_day": time_of_day,
                "exact_times": times,
                "times": times,
                "duration": f"{presc.duration_value} {presc.duration_unit}".strip() if presc.duration_value else "",
                "duration_value": presc.duration_value,
                "duration_unit": presc.duration_unit,
                "special_instructions": presc.special_instructions or "",
                "status": presc.status or "active"
            })
        return prescriptions

    async def create_prescription(self, data, user_id: int):
        from app.models.nurse_model import NursePrescription
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.core.exceptions import BadRequestException, NotFoundException
        from sqlalchemy import select, or_
        from datetime import date, timedelta
        import json
        import re

        # 1. Resolve and validate dates
        start_date = data.start_date or date.today()
        end_date = data.end_date
        if not end_date:
            dur_days = 7
            if data.duration_value is not None:
                try:
                    match = re.search(r'\d+', str(data.duration_value))
                    if match:
                        dur_days = int(match.group())
                except Exception:
                    dur_days = 7
            end_date = start_date + timedelta(days=dur_days)

        if start_date > end_date:
            raise BadRequestException("start_date cannot be after end_date")

        # 2. Validate patient
        patient = await self.db.get(Patient, data.patient_id)
        if not patient or getattr(patient, "is_deleted", False):
            raise NotFoundException(f"Patient with ID {data.patient_id} not found")

        if await self.assignment_repo.is_patient_discharged(data.patient_id):
            raise BadRequestException("Cannot create prescription for a discharged patient.")

        # 3. Resolve doctor (prioritize valid doctor_id)
        doctor = None
        if data.doctor_id:
            doctor = await self.db.get(Doctor, data.doctor_id)
            if doctor and getattr(doctor, "is_deleted", False):
                doctor = None

        # If doctor not found by ID, try resolving by doctor_name
        if not doctor and hasattr(data, "doctor_name") and data.doctor_name:
            doc_name = data.doctor_name.replace("Dr. ", "").replace("Dr.", "").strip()
            parts = doc_name.split()
            if len(parts) >= 2:
                first, last = parts[0], parts[-1]
                q = select(Doctor).where(
                    Doctor.is_deleted == False,
                    or_(
                        Doctor.first_name.ilike(f"%{first}%"),
                        Doctor.last_name.ilike(f"%{last}%")
                    )
                )
                res = await self.db.execute(q)
                doctor = res.scalars().first()
            elif len(parts) == 1:
                q = select(Doctor).where(
                    Doctor.is_deleted == False,
                    or_(
                        Doctor.first_name.ilike(f"%{parts[0]}%"),
                        Doctor.last_name.ilike(f"%{parts[0]}%")
                    )
                )
                res = await self.db.execute(q)
                doctor = res.scalars().first()

        if not doctor:
            # Check if any doctor exists as fallback
            res = await self.db.execute(select(Doctor).where(Doctor.is_deleted == False).limit(1))
            doctor = res.scalars().first()

        if not doctor:
            raise NotFoundException("Doctor not found in the database.")

        dur_val = str(data.duration_value).strip() if data.duration_value is not None else None
        dur_unit = str(data.duration_unit).strip() if data.duration_unit is not None else "days"
        meal_timing = str(data.meal_timing).strip() if data.meal_timing else "after meal"

        if isinstance(data.time_of_day, (list, tuple)):
            time_of_day_str = json.dumps(list(data.time_of_day))
        elif isinstance(data.time_of_day, str):
            time_of_day_str = data.time_of_day
        else:
            time_of_day_str = "[]"

        if isinstance(data.times, dict):
            times_str = json.dumps(data.times)
        elif isinstance(data.times, str):
            times_str = data.times
        else:
            times_str = "{}"

        presc = NursePrescription(
            patient_id=patient.id,
            doctor_id=doctor.id,
            medicine_name=str(data.medicine_name or "").strip(),
            dosage=str(data.dosage or "").strip(),
            frequency=str(data.frequency or "").strip(),
            start_date=start_date,
            end_date=end_date,
            meal_timing=meal_timing,
            time_of_day=time_of_day_str,
            times=times_str,
            duration_value=dur_val,
            duration_unit=dur_unit,
            special_instructions=data.special_instructions,
            status="active"
        )
        self.db.add(presc)
        await self.db.flush()

        return await self.list_prescriptions(patient_id=patient.id)

    async def delete_prescription(self, prescription_id: int, user_id: int):
        from app.models.nurse_model import NursePrescription
        presc = await self.db.get(NursePrescription, prescription_id)
        if not presc:
            raise NotFoundException("Prescription not found")
        await self.db.delete(presc)
        await self.db.commit()

    async def log_medication(self, prescription_id: int, data, user_id: int):
        from app.models.nurse_model import NursePrescription, NurseMedicationLog, Nurse
        from sqlalchemy import select
        import datetime

        presc = await self.db.get(NursePrescription, prescription_id)
        if not presc:
            raise NotFoundException("Prescription not found")

        if presc.patient_id and await self.assignment_repo.is_patient_discharged(presc.patient_id):
            raise BadRequestException("Cannot administer medication to a discharged patient.")

        res = await self.db.execute(select(Nurse).where(Nurse.user_id == user_id))
        nurse = res.scalar_one_or_none()
        nurse_id = nurse.id if nurse else None

        log = NurseMedicationLog(
            prescription_id=prescription_id,
            nurse_id=nurse_id,
            status=data.status,
            time_of_day_slot=data.time_of_day_slot,
            notes=data.notes,
            timestamp=data.timestamp or datetime.datetime.now()
        )
        self.db.add(log)
        await self.db.flush()
        await self.db.commit()

        # Fetch nurse's user to assign nurse_name for serialization
        from app.models.user_model import User
        user = await self.db.get(User, user_id)
        log.nurse_name = user.full_name if user else None

        return log

    async def update_medication_log(
        self,
        log_id: int,
        data: Any,
        user_id: int,
        prescription_id: int | None = None,
    ):
        from app.models.nurse_model import NurseMedicationLog
        log = await self.db.get(NurseMedicationLog, log_id)
        if not log:
            raise NotFoundException("Medication log not found")

        if prescription_id is not None and log.prescription_id != prescription_id:
            raise NotFoundException("Medication log does not belong to the specified prescription")

        if log.prescription_id:
            from app.models.nurse_model import NursePrescription
            presc = await self.db.get(NursePrescription, log.prescription_id)
            if presc and presc.patient_id and await self.assignment_repo.is_patient_discharged(presc.patient_id):
                raise BadRequestException("Cannot administer medication to a discharged patient.")

        update_dict = data.model_dump(exclude_unset=True) if hasattr(data, "model_dump") else data.dict(exclude_unset=True)
        for field, value in update_dict.items():
            setattr(log, field, value)

        await self.db.flush()
        await self.db.commit()
        return await self.get_medication_log(log_id=log.id, prescription_id=prescription_id)

    async def delete_medication_log(self, prescription_id: int, log_id: int, user_id: int):
        from app.models.nurse_model import NurseMedicationLog
        log = await self.db.get(NurseMedicationLog, log_id)
        if not log:
            raise NotFoundException("Log not found")
        await self.db.delete(log)
        await self.db.commit()

    async def get_medication_log(self, log_id: int, prescription_id: int | None = None):
        from app.models.nurse_model import NurseMedicationLog, NursePrescription, Nurse
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.models.user_model import User
        from sqlalchemy import select
        from sqlalchemy.orm import aliased
        from app.schemas.nurse_schema import NurseMedicationLogDetailResponse

        canceller_user = aliased(User)
        query = (
            select(NurseMedicationLog, NursePrescription, Patient, Doctor, User, canceller_user)
            .join(NursePrescription, NurseMedicationLog.prescription_id == NursePrescription.id)
            .outerjoin(Patient, NursePrescription.patient_id == Patient.id)
            .outerjoin(Doctor, NursePrescription.doctor_id == Doctor.id)
            .outerjoin(Nurse, NurseMedicationLog.nurse_id == Nurse.id)
            .outerjoin(User, Nurse.user_id == User.id)
            .outerjoin(canceller_user, NurseMedicationLog.cancelled_by == canceller_user.id)
            .where(NurseMedicationLog.id == log_id)
        )
        if prescription_id is not None:
            query = query.where(NurseMedicationLog.prescription_id == prescription_id)

        res = await self.db.execute(query)
        row = res.first()
        if not row:
            raise NotFoundException("Medication log not found")

        log, presc, patient, doctor, nurse_user, canceller_u = row
        return NurseMedicationLogDetailResponse(
            id=log.id,
            prescription_id=log.prescription_id,
            nurse_id=log.nurse_id,
            nurse_name=nurse_user.full_name if nurse_user else None,
            status=log.status,
            time_of_day_slot=log.time_of_day_slot,
            notes=log.notes,
            timestamp=log.timestamp,
            created_at=log.created_at,
            cancellation_reason=log.cancellation_reason,
            cancelled_by=log.cancelled_by,
            cancelled_by_name=canceller_u.full_name if canceller_u else None,
            cancelled_at=log.cancelled_at,
            medicine_name=presc.medicine_name if presc else None,
            dosage=presc.dosage if presc else None,
            frequency=presc.frequency if presc else None,
            patient_id=patient.id if patient else None,
            patient_name=f"{patient.first_name} {patient.last_name}" if patient else None,
            doctor_id=doctor.id if doctor else None,
            doctor_name=f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None,
            meal_timing=presc.meal_timing if presc else None,
            special_instructions=presc.special_instructions if presc else None,
        )

    async def list_medication_logs(
        self,
        prescription_id: int | None = None,
        patient_id: int | None = None,
        nurse_id: int | None = None,
        status: str | None = None,
        hospital_id: int | None = None,
        search: str | None = None,
        include_summary: bool = False,
    ):
        from app.models.nurse_model import NurseMedicationLog, NursePrescription, Nurse
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.models.user_model import User
        from sqlalchemy import func, select, or_
        from sqlalchemy.orm import aliased
        from app.schemas.nurse_schema import NurseMedicationLogDetailResponse

        if prescription_id is not None and hospital_id is not None:
            presc_check = await self.db.execute(
                select(NursePrescription)
                .join(Patient, NursePrescription.patient_id == Patient.id)
                .where(
                    NursePrescription.id == prescription_id,
                    Patient.hospital_id == hospital_id,
                )
            )
            if not presc_check.scalar_one_or_none():
                raise NotFoundException("Prescription not found in this hospital context.")

        canceller_user = aliased(User)
        query = (
            select(NurseMedicationLog, NursePrescription, Patient, Doctor, User, canceller_user)
            .join(NursePrescription, NurseMedicationLog.prescription_id == NursePrescription.id)
            .outerjoin(Patient, NursePrescription.patient_id == Patient.id)
            .outerjoin(Doctor, NursePrescription.doctor_id == Doctor.id)
            .outerjoin(Nurse, NurseMedicationLog.nurse_id == Nurse.id)
            .outerjoin(User, Nurse.user_id == User.id)
            .outerjoin(canceller_user, NurseMedicationLog.cancelled_by == canceller_user.id)
            .order_by(NurseMedicationLog.timestamp.desc())
        )
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)
        if prescription_id is not None:
            query = query.where(NurseMedicationLog.prescription_id == prescription_id)
        if patient_id is not None:
            query = query.where(NursePrescription.patient_id == patient_id)
        if nurse_id is not None:
            query = query.where(NurseMedicationLog.nurse_id == nurse_id)
        if status:
            query = query.where(func.lower(NurseMedicationLog.status) == status.strip().lower())
        if search and str(search).strip():
            term = f"%{str(search).strip().lower()}%"
            query = query.where(
                or_(
                    func.lower(NursePrescription.medicine_name).like(term),
                    func.lower(NurseMedicationLog.notes).like(term),
                    func.lower(NurseMedicationLog.time_of_day_slot).like(term),
                    func.lower(NurseMedicationLog.status).like(term),
                    func.lower(User.full_name).like(term),
                    func.lower(Patient.first_name).like(term),
                    func.lower(Patient.last_name).like(term),
                )
            )

        res = await self.db.execute(query)
        rows = res.all()

        results = []
        for log, presc, patient, doctor, nurse_user, canceller_u in rows:
            results.append(
                NurseMedicationLogDetailResponse(
                    id=log.id,
                    prescription_id=log.prescription_id,
                    nurse_id=log.nurse_id,
                    nurse_name=nurse_user.full_name if nurse_user else None,
                    status=log.status,
                    time_of_day_slot=log.time_of_day_slot,
                    notes=log.notes,
                    timestamp=log.timestamp,
                    created_at=log.created_at,
                    cancellation_reason=log.cancellation_reason,
                    cancelled_by=log.cancelled_by,
                    cancelled_by_name=canceller_u.full_name if canceller_u else None,
                    cancelled_at=log.cancelled_at,
                    medicine_name=presc.medicine_name if presc else None,
                    dosage=presc.dosage if presc else None,
                    frequency=presc.frequency if presc else None,
                    patient_id=patient.id if patient else None,
                    patient_name=f"{patient.first_name} {patient.last_name}" if patient else None,
                    doctor_id=doctor.id if doctor else None,
                    doctor_name=f"Dr. {doctor.first_name} {doctor.last_name}" if doctor else None,
                    meal_timing=presc.meal_timing if presc else None,
                    special_instructions=presc.special_instructions if presc else None,
                )
            )

        if include_summary:
            from app.utils.helpers import get_today_ist
            import json
            import datetime

            today = get_today_ist()
            today_start = datetime.datetime.combine(today, datetime.time.min)
            today_end = datetime.datetime.combine(today, datetime.time.max)

            # Query logs matching structural scope (unfiltered by status/search) for summary counts
            all_logs_query = (
                select(NurseMedicationLog)
                .join(NursePrescription, NurseMedicationLog.prescription_id == NursePrescription.id)
                .outerjoin(Patient, NursePrescription.patient_id == Patient.id)
            )
            if hospital_id is not None:
                all_logs_query = all_logs_query.where(Patient.hospital_id == hospital_id)
            if prescription_id is not None:
                all_logs_query = all_logs_query.where(NurseMedicationLog.prescription_id == prescription_id)
            if patient_id is not None:
                all_logs_query = all_logs_query.where(NursePrescription.patient_id == patient_id)
            if nurse_id is not None:
                all_logs_query = all_logs_query.where(NurseMedicationLog.nurse_id == nurse_id)

            all_logs_res = await self.db.execute(all_logs_query)
            all_logs = all_logs_res.scalars().all()

            given_today = sum(
                1 for l in all_logs
                if (l.status or "").strip().lower() == "administered"
                and l.timestamp
                and today_start <= l.timestamp <= today_end
            )

            missed_dose = sum(
                1 for l in all_logs
                if (l.status or "").strip().lower() in ("missed", "misses dose", "missed dose")
            )

            pending_due_logs = sum(
                1 for l in all_logs
                if (l.status or "").strip().lower() in ("pending", "due", "pending/due")
            )

            pending_due = pending_due_logs
            if prescription_id is not None:
                presc_obj = await self.db.get(NursePrescription, prescription_id)
                total_prescriptions = 1
                if presc_obj and presc_obj.patient_id:
                    patient_presc_count = await self.db.scalar(
                        select(func.count(NursePrescription.id)).where(
                            NursePrescription.patient_id == presc_obj.patient_id
                        )
                    )
                    if patient_presc_count:
                        total_prescriptions = patient_presc_count

                if pending_due == 0 and presc_obj:
                    try:
                        slots = json.loads(presc_obj.time_of_day) if presc_obj.time_of_day else []
                        if isinstance(slots, list) and len(slots) > 0:
                            is_active_today = True
                            if presc_obj.start_date and today < presc_obj.start_date:
                                is_active_today = False
                            if presc_obj.end_date and today > presc_obj.end_date:
                                is_active_today = False
                            if is_active_today:
                                pending_due = max(0, len(slots) - given_today - missed_dose)
                    except Exception:
                        pass
            else:
                presc_scope_query = (
                    select(NursePrescription)
                    .outerjoin(Patient, NursePrescription.patient_id == Patient.id)
                )
                if hospital_id is not None:
                    presc_scope_query = presc_scope_query.where(Patient.hospital_id == hospital_id)
                if patient_id is not None:
                    presc_scope_query = presc_scope_query.where(NursePrescription.patient_id == patient_id)
                scoped_prescriptions = (await self.db.execute(presc_scope_query)).scalars().all()
                total_prescriptions = len(scoped_prescriptions)

                if pending_due == 0 and scoped_prescriptions:
                    done_today_by_presc: dict[int, int] = {}
                    for l in all_logs:
                        st = (l.status or "").strip().lower()
                        is_done_today = (
                            (st == "administered" and l.timestamp and today_start <= l.timestamp <= today_end)
                            or st in ("missed", "misses dose", "missed dose")
                        )
                        if is_done_today and l.prescription_id is not None:
                            done_today_by_presc[l.prescription_id] = done_today_by_presc.get(l.prescription_id, 0) + 1

                    calc_due = 0
                    for p in scoped_prescriptions:
                        if (getattr(p, "status", "active") or "active").strip().lower() != "active":
                            continue
                        if p.start_date and today < p.start_date:
                            continue
                        if p.end_date and today > p.end_date:
                            continue
                        try:
                            slots = json.loads(p.time_of_day) if p.time_of_day else []
                            if isinstance(slots, list) and len(slots) > 0:
                                calc_due += max(0, len(slots) - done_today_by_presc.get(p.id, 0))
                        except Exception:
                            pass
                    pending_due = calc_due

            return {
                "items": results,
                "total": len(results),
                "total_prescription": total_prescriptions,
                "given_today": given_today,
                "pending_due": pending_due,
                "missed_dose": missed_dose,
            }

        return results

    async def cancel_medication_log(
        self,
        log_id: int,
        cancellation_reason: str,
        user_id: int,
        prescription_id: int | None = None,
    ):
        from app.models.nurse_model import NurseMedicationLog
        import datetime

        log = await self.db.get(NurseMedicationLog, log_id)
        if not log:
            raise NotFoundException("Medication log not found")

        if prescription_id is not None and log.prescription_id != prescription_id:
            raise NotFoundException("Medication log does not belong to the specified prescription")

        if log.status == "Cancelled":
            raise BadRequestException("Medication log is already cancelled")

        reason_clean = cancellation_reason.strip() if cancellation_reason else ""
        if not reason_clean:
            raise BadRequestException("cancellation_reason is mandatory and cannot be empty")

        log.status = "Cancelled"
        log.cancellation_reason = reason_clean
        log.cancelled_by = user_id
        log.cancelled_at = datetime.datetime.now()

        await self.db.flush()
        await self.db.commit()

        return await self.get_medication_log(log_id=log.id, prescription_id=prescription_id)

    async def list_medication_schedules(self, hospital_id: int | None = None):
        from sqlalchemy import select, func
        from app.models.nurse_model import NursePrescription, NurseMedicationLog
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.models.user_model import User
        from app.models.nurse_model import Nurse
        import json
        import datetime

        today_ist = get_today_ist()
        today_start = datetime.datetime.combine(today_ist, datetime.time.min)
        today_end = datetime.datetime.combine(today_ist, datetime.time.max)

        query = (
            select(NursePrescription, Patient, Doctor)
            .join(Patient, NursePrescription.patient_id == Patient.id)
            .join(Doctor, NursePrescription.doctor_id == Doctor.id)
            .where(
                func.lower(NursePrescription.status) == "active",
                NursePrescription.start_date <= today_ist,
                NursePrescription.end_date >= today_ist,
            )
        )
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)

        result = await self.db.execute(query)
        rows = result.all()
        if not rows:
            return []

        presc_ids = [presc.id for presc, _, _ in rows]
        logs_query = (
            select(NurseMedicationLog, User)
            .outerjoin(Nurse, NurseMedicationLog.nurse_id == Nurse.id)
            .outerjoin(User, Nurse.user_id == User.id)
            .where(
                NurseMedicationLog.prescription_id.in_(presc_ids),
                NurseMedicationLog.timestamp.between(today_start, today_end),
                func.lower(NurseMedicationLog.status).notin_(["cancelled", "deleted"]),
            )
            .order_by(NurseMedicationLog.timestamp.asc(), NurseMedicationLog.id.asc())
        )

        logs_result = await self.db.execute(logs_query)
        logs_rows = logs_result.all()

        logs_map: dict[tuple[int, str], dict] = {}
        for log, user in logs_rows:
            slot_key = (log.time_of_day_slot or "").strip().lower()
            key = (log.prescription_id, slot_key)
            logs_map[key] = {
                "id": log.id,
                "status": log.status,
                "nurse_id": f"NUR-00{log.nurse_id}" if log.nurse_id else "—",
                "nurse_name": user.full_name if user else "—",
                "notes": log.notes or "",
                "time": log.timestamp.strftime("%I:%M %p Today") if log.timestamp else "—",
            }

        schedules = []
        for presc, patient, doctor in rows:
            try:
                parsed_tod = json.loads(presc.time_of_day) if presc.time_of_day else ["Morning"]
                time_of_day = parsed_tod if isinstance(parsed_tod, list) and parsed_tod else ["Morning"]
            except (ValueError, TypeError):
                time_of_day = ["Morning"]

            try:
                parsed_times = json.loads(presc.times) if presc.times else {}
                times = parsed_times if isinstance(parsed_times, dict) else {}
            except (ValueError, TypeError):
                times = {}

            for slot in time_of_day:
                slot_str = str(slot).strip()
                slot_time = times.get(slot, times.get(slot_str, "08:00 AM"))
                slot_log = logs_map.get((presc.id, slot_str.lower()))

                status = "Due"
                administered = False
                missed = False
                log_id = ""
                nurse_id = "—"
                nurse_name = "—"
                admin_time = "—"

                if slot_log:
                    status = slot_log["status"]
                    if (status or "").strip().lower() == "administered":
                        administered = True
                    elif (status or "").strip().lower() == "missed":
                        missed = True
                    log_id = str(slot_log["id"])
                    nurse_id = slot_log["nurse_id"]
                    nurse_name = slot_log["nurse_name"]
                    admin_time = slot_log["time"]

                schedules.append({
                    "id": f"sched_{presc.id}_{slot_str}",
                    "prescription_db_id": presc.id,
                    "patient_db_id": patient.id,
                    "log_id": log_id,
                    "admin_id": f"ADM-400{log_id}" if log_id else "—",
                    "patientId": f"P-100{patient.id}",
                    "patient_id": f"P-100{patient.id}",
                    "patientName": f"{patient.first_name} {patient.last_name}",
                    "room": "Ward-101",
                    "medicine": presc.medicine_name,
                    "medicine_name": presc.medicine_name,
                    "dosage": presc.dosage,
                    "scheduledTime": slot_time,
                    "administered": administered,
                    "missed": missed,
                    "status": status,
                    "nurse_id": nurse_id,
                    "nurse_name": nurse_name,
                    "administered_time": admin_time,
                    "time_of_day_slot": slot_str,
                    "medication_id": f"MED-10{presc.id}",
                    "frequency": presc.frequency,
                    "start_date": presc.start_date.isoformat(),
                    "end_date": presc.end_date.isoformat(),
                    "doctor_id": f"DOC-20{doctor.id}",
                    "doctor_name": f"Dr. {doctor.first_name} {doctor.last_name}",
                    "notes": slot_log["notes"] if slot_log else "",
                })
        return schedules

    async def get_dashboard_overview(
        self, current_user: "User", nurse_id: int | None = None, hospital_id: int | None = None
    ) -> "NurseDashboardResponse":
        from datetime import timezone, timedelta, time, datetime
        from sqlalchemy import select, func, or_, and_, cast, Date
        from sqlalchemy.orm import selectinload
        from app.models.nurse_model import Nurse, NursePatientAssignment, NurseNotification
        from app.models.notification_model import Notification
        from app.models.bed_allocation_model import Bed
        from app.models.patient_model import Patient
        from app.models.audit_log_model import AuditLog
        from app.core.constants import UserRole
        from app.core.exceptions import BadRequestException, NotFoundException, ForbiddenException
        from app.schemas.nurse_schema import (
            UpcomingMedicationResponse,
            CriticalAlertResponse,
            RecentActivityResponse,
            NurseAssignedPatientStatusResponse,
            NurseShiftResponse,
        )

        if hospital_id is None:
            from app.core.dependencies import resolve_tenant_id
            hospital_id = resolve_tenant_id(current_user)

        role_name = current_user.role.name if (current_user and current_user.role) else ""
        is_nurse = role_name.strip().lower() == "nurse"

        if role_name != UserRole.SUPER_ADMIN and hospital_id is None:
            raise ForbiddenException("Valid hospital tenant context is required")

        # 1. Resolve nurse
        nurse = None
        if is_nurse:
            # If the authenticated user is a Nurse, automatically resolve their own Nurse profile
            res = await self.db.execute(
                select(Nurse).options(selectinload(Nurse.user)).where(Nurse.user_id == current_user.id)
            )
            nurse = res.scalar_one_or_none()
            if not nurse:
                res = await self.db.execute(
                    select(Nurse).options(selectinload(Nurse.user)).where(Nurse.id == current_user.id)
                )
                nurse = res.scalar_one_or_none()
            if not nurse:
                raise NotFoundException("Nurse not found")
        else:
            # If the authenticated user is a non-Nurse user and nurse_id is missing, raise BadRequestException
            if nurse_id is None:
                raise BadRequestException("Nurse ID is required for non-nurse users to view dashboard")

            scope_hid = hospital_id if role_name != UserRole.SUPER_ADMIN else hospital_id
            query = select(Nurse).options(selectinload(Nurse.user)).where(Nurse.id == nurse_id)
            if role_name != UserRole.SUPER_ADMIN:
                query = query.where(Nurse.hospital_id == hospital_id)
            res = await self.db.execute(query)
            nurse = res.scalar_one_or_none()
            if not nurse:
                query_fallback = select(Nurse).options(selectinload(Nurse.user)).where(Nurse.user_id == nurse_id)
                if role_name != UserRole.SUPER_ADMIN:
                    query_fallback = query_fallback.where(Nurse.hospital_id == hospital_id)
                res = await self.db.execute(query_fallback)
                nurse = res.scalar_one_or_none()
            if not nurse and isinstance(self.repo, NurseRepository):
                nurse, _ = await self.repo.get_by_staff_id_with_details(nurse_id, hospital_id=scope_hid)
            if not nurse:
                raise NotFoundException("Nurse not found")

        # 2. Preserve existing hospital/tenant isolation
        if role_name != UserRole.SUPER_ADMIN:
            if nurse.hospital_id is None or nurse.hospital_id != hospital_id:
                raise ForbiddenException("Cross-tenant access is prohibited")

        from app.core.constants import BedStatus

        # Fetch bed counts (scoped to tenant)
        effective_hosp_id = hospital_id or (nurse.hospital_id if nurse else None)
        occupied_beds = (
            await self.db.scalar(self._build_bed_count_query(effective_hosp_id, BedStatus.OCCUPIED.value))
        ) or 0
        available_beds = (
            await self.db.scalar(self._build_bed_count_query(effective_hosp_id, BedStatus.AVAILABLE.value))
        ) or 0
        reserved_beds = (
            await self.db.scalar(self._build_bed_count_query(effective_hosp_id, BedStatus.RESERVED.value))
        ) or 0
        cleaning_beds = (
            await self.db.scalar(self._build_bed_count_query(effective_hosp_id, BedStatus.CLEANING.value))
        ) or 0
        maintenance_beds = (
            await self.db.scalar(self._build_bed_count_query(effective_hosp_id, BedStatus.MAINTENANCE.value))
        ) or 0
        total_beds = (
            occupied_beds
            + available_beds
            + reserved_beds
            + cleaning_beds
            + maintenance_beds
        )

        # Timezones
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(ist_tz)
        today_start = datetime.combine(now_ist.date(), time.min)
        tomorrow_start = today_start + timedelta(days=1)

        # Use only target nurse's user_id, do not mix requesting admin's user ID
        target_user_ids = [nurse.user_id] if (nurse and nurse.user_id is not None) else []

        # 1. Assigned Patients (Active assignment, active patient status, and not discharged)
        assigned_patients = await self.assignment_repo.list_patients_by_nurse(nurse.id, status="Active", limit=500)
        scoped_assigned_patients = [
            p for p in assigned_patients if hospital_id is None or p.hospital_id == hospital_id
        ]
        active_discharged_pids = await self._resolve_discharged_patient_ids(
            [p.id for p in scoped_assigned_patients]
        )
        assigned_pids = {
            p.id
            for p in scoped_assigned_patients
            if self._is_patient_record_active(p) and p.id not in active_discharged_pids
        }
        assigned_patients_count = len(assigned_pids)

        # 2. Today's Patients (admitted today or assigned today, excluding inactive/discharged)
        today_patients_query = select(func.count(NursePatientAssignment.id)).join(
            Patient, NursePatientAssignment.patient_id == Patient.id
        ).where(
            NursePatientAssignment.nurse_id == nurse.id,
            NursePatientAssignment.status == "Active",
            NursePatientAssignment.created_at >= today_start,
            NursePatientAssignment.created_at < tomorrow_start,
            Patient.is_deleted.is_(False),
            func.lower(func.coalesce(Patient.status, "active")) == "active",
            func.lower(func.coalesce(NursePatientAssignment.patient_status, "")) != "discharged",
        )
        if active_discharged_pids:
            today_patients_query = today_patients_query.where(
                NursePatientAssignment.patient_id.notin_(active_discharged_pids)
            )
        if hospital_id is not None:
            today_patients_query = today_patients_query.where(Patient.hospital_id == hospital_id)
        today_patients_count = (await self.db.scalar(today_patients_query)) or 0
        if today_patients_count == 0:
            today_patients_count = assigned_patients_count

        # 3. Pending & Upcoming Medications (today's active-duration dosages only, with status)
        schedules = await self.list_medication_schedules(hospital_id=effective_hosp_id)
        today_str = now_ist.date().isoformat()
        pending_meds_count = 0
        upcoming_medications_list = []

        def _parse_sched_time(raw_t: str | None) -> time:
            txt = (raw_t or "").strip()
            for fmt in ("%I:%M %p", "%H:%M:%S", "%H:%M"):
                try:
                    return datetime.strptime(txt, fmt).time()
                except ValueError:
                    continue
            return time.max

        for s in schedules:
            pid = s.get("patient_db_id")
            if pid is None:
                try:
                    pid = int(str(s.get("patient_id", "")).replace("P-100", ""))
                except ValueError:
                    digits = "".join(filter(str.isdigit, str(s.get("patient_id", ""))))
                    pid = int(digits) if digits else None
            if pid not in assigned_pids:
                continue

            # Guard against expired or future prescriptions even if schedules were overridden/mocked
            start_s = s.get("start_date")
            end_s = s.get("end_date")
            if start_s and str(start_s) > today_str:
                continue
            if end_s and str(end_s) < today_str:
                continue

            med_status = (s.get("status") or "Due").strip()
            if med_status.lower() == "due":
                pending_meds_count += 1

            upcoming_medications_list.append(
                UpcomingMedicationResponse(
                    patient_id=pid,
                    patient_name=s.get("patientName", ""),
                    medicine_name=s.get("medicine_name", ""),
                    dosage=s.get("dosage"),
                    scheduled_time=s.get("scheduledTime", ""),
                    time_of_day_slot=s.get("time_of_day_slot"),
                    status=med_status,
                )
            )

        status_priority = {"due": 0, "missed": 1, "administered": 2}
        upcoming_medications_list.sort(
            key=lambda item: (
                status_priority.get((item.status or "").strip().lower(), 3),
                _parse_sched_time(item.scheduled_time),
            )
        )
        upcoming_medications = upcoming_medications_list[:10]

        # 4. Critical Patients (Unique active assigned patients with Critical status or active critical alerts)
        critical_notif_condition = and_(
            Notification.reference_id == NursePatientAssignment.patient_id,
            Notification.user_id.in_(target_user_ids),
            Notification.notification_type.in_([
                "CRITICAL_ALERT",
                "CRITICAL_PATIENT_ALERT",
                "PATIENT_EMERGENCY_ALERT",
                "CRITICAL_VALUE",
            ]),
            Notification.is_read.is_(False),
            Notification.is_deleted.is_(False),
        )
        if hospital_id is not None:
            critical_notif_condition = and_(
                critical_notif_condition,
                or_(Notification.hospital_id == hospital_id, Notification.hospital_id.is_(None)),
            )

        critical_patients_query = (
            select(func.count(func.distinct(NursePatientAssignment.patient_id)))
            .join(Patient, NursePatientAssignment.patient_id == Patient.id)
            .outerjoin(Notification, critical_notif_condition)
            .where(
                NursePatientAssignment.nurse_id == nurse.id,
                NursePatientAssignment.status == "Active",
                Patient.is_deleted.is_(False),
                func.lower(func.coalesce(Patient.status, "active")) == "active",
                func.lower(func.coalesce(NursePatientAssignment.patient_status, "")) != "discharged",
                or_(
                    func.lower(NursePatientAssignment.patient_status) == "critical",
                    Notification.id.isnot(None),
                )
            )
        )
        if active_discharged_pids:
            critical_patients_query = critical_patients_query.where(
                NursePatientAssignment.patient_id.notin_(active_discharged_pids)
            )
        if hospital_id is not None:
            critical_patients_query = critical_patients_query.where(Patient.hospital_id == hospital_id)
        critical_patients_count = (await self.db.scalar(critical_patients_query)) or 0

        # 5. Doctor Instructions (Active notifications)
        doc_inst_query = select(func.count(Notification.id)).where(
            Notification.user_id.in_(target_user_ids),
            Notification.notification_type == "DOCTOR_INSTRUCTION",
            Notification.is_read.is_(False),
            Notification.is_deleted.is_(False)
        )
        if hospital_id is not None:
            doc_inst_query = doc_inst_query.where(
                or_(Notification.hospital_id == hospital_id, Notification.hospital_id.is_(None))
            )
        doc_instr_notif = (await self.db.scalar(doc_inst_query)) or 0
        nurse_notif_instr = (await self.db.scalar(
            select(func.count(NurseNotification.id))
            .where(
                NurseNotification.nurse_id == nurse.id,
                func.lower(NurseNotification.notification_type).in_(["doctor_instruction", "doctor instruction", "instruction"]),
                NurseNotification.status == "Active"
            )
        )) or 0
        doctor_instructions_count = doc_instr_notif + nurse_notif_instr

        # 6. Critical Alerts List (Latest 10)
        critical_alerts_query = (
            select(Notification, Patient)
            .join(Patient, Patient.id == Notification.reference_id)
            .where(
                Notification.user_id.in_(target_user_ids),
                Notification.notification_type == "CRITICAL_ALERT",
                Notification.is_deleted.is_(False)
            )
        )
        if hospital_id is not None:
            critical_alerts_query = critical_alerts_query.where(
                Patient.hospital_id == hospital_id,
                or_(Notification.hospital_id == hospital_id, Notification.hospital_id.is_(None))
            )
        critical_alerts_query = critical_alerts_query.order_by(Notification.created_at.desc()).limit(10)
        critical_alerts_res = await self.db.execute(critical_alerts_query)
        critical_alerts = [
            CriticalAlertResponse(
                patient_id=pat.id,
                patient_name=f"{pat.first_name} {pat.last_name}",
                alert_type=notif.title or "Critical Patient Alert",
                priority=notif.priority or "HIGH",
                created_at=notif.created_at
            )
            for notif, pat in critical_alerts_res.all()
        ]

        # 7. Recent Activities (Latest 10)
        activities_query = (
            select(AuditLog)
            .where(AuditLog.user_id.in_(target_user_ids))
            .order_by(AuditLog.created_at.desc())
            .limit(10)
        )
        if hospital_id is not None:
            activities_query = activities_query.where(
                or_(AuditLog.hospital_id == hospital_id, AuditLog.hospital_id.is_(None))
            )
        activities_res = await self.db.execute(activities_query)
        recent_activities = [
            RecentActivityResponse(
                id=log.id,
                action=log.action,
                resource=log.resource,
                details=log.details,
                created_at=log.created_at
            )
            for log in activities_res.scalars().all()
        ]

        # 8. Assigned Patients List (Detailed, reflecting current active/inactive/discharged connectivity)
        assigned_rows = await self.assignment_repo.list_patient_statuses_by_nurse(
            nurse_id=nurse.id,
            skip=0,
            limit=100
        )
        if hospital_id is not None:
            assigned_rows = [row for row in assigned_rows if row[0].hospital_id == hospital_id]

        # Deduplicate multiple historical assignments per patient (prefer Active, then latest assignment id)
        dedup_by_pid: dict[int, tuple[Any, Any]] = {}
        for pat, assignment in assigned_rows:
            existing = dedup_by_pid.get(pat.id)
            if existing is None:
                dedup_by_pid[pat.id] = (pat, assignment)
            else:
                _, prev_assign = existing
                curr_active = (getattr(assignment, "status", "") or "").strip().lower() == "active"
                prev_active = (getattr(prev_assign, "status", "") or "").strip().lower() == "active"
                if (curr_active and not prev_active) or (
                    curr_active == prev_active and getattr(assignment, "id", 0) > getattr(prev_assign, "id", 0)
                ):
                    dedup_by_pid[pat.id] = (pat, assignment)
        assigned_rows = list(dedup_by_pid.values())

        row_discharged_pids = await self._resolve_discharged_patient_ids([pat.id for pat, _ in assigned_rows])
        assigned_patients_list = [
            self._build_assigned_patient_status_item(pat, assignment, row_discharged_pids)
            for pat, assignment in assigned_rows
        ]

        # 9. Staff Duty Schedules & Shift Details List
        staff = await self._resolve_staff_for_nurse(nurse)
        raw_staff_schedules = (
            await self._get_staff_schedules(staff.id) if staff else []
        )
        staff_schedules_resp = [
            StaffScheduleResponse.model_validate(s) for s in raw_staff_schedules
        ]
        if raw_staff_schedules:
            shift_details = [
                self._staff_schedule_to_shift_response(
                    nurse.id, item, reference_date=today_ist
                )
                for item in raw_staff_schedules[:10]
            ]
        else:
            shift_items = await self.shift_repo.list_by_nurse(
                nurse_id=nurse.id,
                skip=0,
                limit=10,
                sort_by="shift_date",
                sort_order="desc"
            )
            shift_details = [
                NurseShiftResponse.model_validate(item)
                for item in shift_items
            ]

        # 10. Alerts (alias of critical_alerts)
        alerts = critical_alerts

        nurse_name = nurse.user.full_name if (nurse and nurse.user) else None
        return NurseDashboardResponse(
            nurse_id=nurse.id,
            nurse_code=nurse.nurse_code,
            nurse_name=nurse_name,
            staff_id=staff.id if staff else None,
            staff_code=staff.staff_code if staff else None,
            assigned_patients=assigned_patients_count,
            today_patients=today_patients_count,
            pending_medications=pending_meds_count,
            critical_patients=critical_patients_count,
            doctor_instructions=doctor_instructions_count,
            total_beds=total_beds,
            occupied_beds=occupied_beds,
            available_beds=available_beds,
            reserved_beds=reserved_beds,
            cleaning_beds=cleaning_beds,
            maintenance_beds=maintenance_beds,
            upcoming_medications=upcoming_medications,
            critical_alerts=critical_alerts,
            recent_activities=recent_activities,
            assigned_patients_list=assigned_patients_list,
            shift_details=shift_details,
            staff_schedules=staff_schedules_resp,
            alerts=alerts
        )

    async def assign_patient(
        self, nurse_id: int, data: NursePatientAssignmentCreate, user_id: int
    ) -> NursePatientAssignmentResponse:
        from app.models.patient_model import Patient
        from app.models.nurse_model import NursePatientAssignment

        nurse = await self._get_nurse_or_raise(nurse_id)
        nurse_id = nurse.id

        patient = await self.db.get(Patient, data.patient_id)
        if not patient or patient.is_deleted:
            raise NotFoundException("Patient not found")

        if await self.assignment_repo.is_patient_discharged(data.patient_id):
            raise BadRequestException("Cannot assign a discharged patient to a nurse.")

        # Check if patient currently has an active bed allocation
        from sqlalchemy import select
        from app.models.bed_allocation_model import Bed

        bed_stmt = select(Bed).where(Bed.patient_id == data.patient_id, Bed.status == "Occupied")
        bed_result = await self.db.execute(bed_stmt)
        active_bed = bed_result.scalar_one_or_none()
        if not active_bed:
            raise BadRequestException("Patient does not have an active bed allocation")

        # Check if already assigned actively
        existing = await self.assignment_repo.get_active_assignment(nurse_id, data.patient_id)
        if existing:
            raise BadRequestException("Patient is already actively assigned to this nurse")

        assignment = NursePatientAssignment(
            nurse_id=nurse_id,
            patient_id=data.patient_id,
            patient_status=data.patient_status,
            notes=data.notes,
            status="Active"
        )
        assignment = await self.assignment_repo.create(assignment)
        await self.audit_repo.create(
            "create", "nurses", user_id=user_id, resource_id=str(assignment.id)
        )
        return NursePatientAssignmentResponse.model_validate(assignment)

    async def create_task(
        self,
        nurse_id: int,
        data: NurseTaskCreate,
        user_id: int,
        hospital_id: int | None = None,
    ) -> NurseTaskCreateResponse:
        from app.models.patient_model import Patient
        from app.models.nurse_model import NurseTask

        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        nurse_id = nurse.id

        patient = await self.db.get(Patient, data.patient_id)
        if not patient or patient.is_deleted:
            raise NotFoundException("Patient not found")
        if nurse.hospital_id is not None and patient.hospital_id != nurse.hospital_id:
            raise ForbiddenException("Cross-tenant patient task assignment is prohibited")

        if await self.assignment_repo.is_patient_discharged(data.patient_id):
            raise BadRequestException("Cannot assign tasks to a discharged patient.")

        # Validate that the patient is actively allocated to this nurse
        assignment = await self.assignment_repo.get_active_assignment(nurse_id, data.patient_id)
        if not assignment:
            raise BadRequestException("Task can only be assigned to allocated patients only")

        # Validate that due_date is present or future date
        from app.utils.helpers import get_today_ist
        if data.due_date and data.due_date < get_today_ist():
            raise BadRequestException("Task due date cannot be in the past. Only present and future dates are allowed.")

        staff = await self._resolve_staff_for_nurse(nurse)
        resolved_schedule = None
        if data.staff_schedule_id is not None:
            resolved_schedule = await self._validate_staff_schedule(nurse, data.staff_schedule_id)
        elif staff is not None:
            schedules = await self._get_staff_schedules(staff.id, active_only=True)
            resolved_schedule = next(
                (s for s in schedules if s.day_of_week == data.due_date.weekday()),
                None,
            )

        task = NurseTask(
            nurse_id=nurse_id,
            patient_id=data.patient_id,
            staff_schedule_id=resolved_schedule.id if resolved_schedule else None,
            title=data.title,
            description=data.description,
            due_date=data.due_date,
            priority=data.priority,
            status="Pending"
        )
        task = await self.task_repo.create(task)
        await self.audit_repo.create(
            "create", "nurses", user_id=user_id, resource_id=str(task.id)
        )

        try:
            if nurse and nurse.user_id:
                from app.services.notification_service import NotificationService
                notif_service = NotificationService(self.db)
                priority_val = "HIGH" if (task.priority or "").lower() == "high" else "NORMAL"
                await notif_service.dispatch_notification(
                    user_id=nurse.user_id,
                    title="New Nurse Task Assigned",
                    message=f"You have been assigned a new task: {task.title}",
                    notification_type="NURSE_TASK",
                    reference_type="NURSE_TASK",
                    reference_id=task.id,
                    priority=priority_val,
                )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch nurse task notification: %s", notif_exc)

        return NurseTaskCreateResponse.model_validate(task)

    async def get_task(
        self,
        nurse_id: int,
        task_id: int,
        current_user = None,
        hospital_id: int | None = None,
    ) -> NurseTaskResponse:
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        nurse_id = nurse.id
        task = await self.task_repo.get_by_id(task_id, nurse_id)
        if not task:
            raise NotFoundException("Nurse task not found")
        staff = await self._resolve_staff_for_nurse(nurse)
        return self._build_task_response(task, staff_id=staff.id if staff else None)

    async def delete_task(
        self,
        nurse_id: int,
        task_id: int,
        user_id: int,
        hospital_id: int | None = None,
    ) -> None:
        nurse = await self._get_nurse_or_raise(nurse_id, hospital_id=hospital_id)
        nurse_id = nurse.id
        task = await self.task_repo.get_by_id(task_id, nurse_id)
        if not task:
            raise NotFoundException("Nurse task not found")
        await self.db.delete(task)
        await self.db.commit()
        await self.audit_repo.create(
            "delete", "nurses", user_id=user_id, resource_id=str(task_id)
        )

