from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.constants import LabOrderStatus
from app.models.department_model import Department
from app.models.doctor_model import Doctor
from app.models.lab_model import TestOrder
from app.models.nurse_model import (
    Nurse,
    NurseAttendance,
    NurseHandoverNote,
    NurseNotification,
    NursePatientAssignment,
    NurseShift,
    NurseTask,
    PatientVital,
)
from app.models.patient_model import Patient
from app.models.user_model import User


class NurseRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_query(self, hospital_id: int | None = None):
        query = (
            select(Nurse)
            .outerjoin(Nurse.department)
            .outerjoin(Nurse.user)
            .options(
                selectinload(Nurse.user).selectinload(User.role),
                selectinload(Nurse.department),
            )
        )
        if hospital_id is not None:
            query = query.where(Nurse.hospital_id == hospital_id)
        return query

    async def list_all(
        self,
        skip: int | None = 0,
        limit: int | None = 20,
        department_id: int | None = None,
        shift: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        hospital_id: int | None = None,
    ) -> list[Nurse]:
        query = self._base_query(hospital_id=hospital_id)
        if department_id:
            query = query.where(Nurse.department_id == department_id)
        if shift:
            query = query.where(Nurse.shift == shift)
        column = getattr(Nurse, sort_by, Nurse.created_at)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        if skip is not None and limit is not None:
            query = query.offset(skip).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().unique().all())

    async def count_all(
        self,
        department_id: int | None = None,
        shift: str | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count()).select_from(Nurse)
        if hospital_id is not None:
            query = query.where(Nurse.hospital_id == hospital_id)
        if department_id:
            query = query.where(Nurse.department_id == department_id)
        if shift:
            query = query.where(Nurse.shift == shift)
        return await self.db.scalar(query) or 0

    async def get_by_id(self, nurse_id: int, hospital_id: int | None = None) -> Nurse | None:
        result = await self.db.execute(self._base_query(hospital_id=hospital_id).where(Nurse.id == nurse_id))
        return result.scalar_one_or_none()

    async def get_by_id_with_details(self, nurse_id: int, hospital_id: int | None = None) -> Nurse | None:
        query = (
            select(Nurse)
            .options(
                selectinload(Nurse.user).selectinload(User.role),
                selectinload(Nurse.department),
            )
            .where(Nurse.id == nurse_id)
        )
        if hospital_id is not None:
            query = query.where(Nurse.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_staff_for_nurse(self, nurse: Nurse):
        from app.models.staff_model import Staff

        user_email = nurse.user.email if getattr(nurse, "user", None) else None
        match_clauses = []
        if user_email:
            match_clauses.append(func.lower(Staff.email) == user_email.strip().lower())
        if nurse.nurse_code:
            match_clauses.append(func.lower(Staff.staff_code) == nurse.nurse_code.strip().lower())
        if not match_clauses:
            return None

        query = (
            select(Staff)
            .options(selectinload(Staff.department), selectinload(Staff.role))
            .where(
                Staff.is_deleted.is_(False),
                or_(*match_clauses),
            )
        )
        if nurse.hospital_id is not None:
            query = query.where(Staff.hospital_id == nurse.hospital_id)
        result = await self.db.execute(query)
        return result.scalars().first()

    async def get_staff_map_for_nurses(self, nurses: list[Nurse]) -> dict[int, object]:
        """Bulk-resolve Staff records linked to a list of Nurse rows via email or nurse_code."""
        if not nurses:
            return {}
        from app.models.staff_model import Staff

        emails = {
            n.user.email.strip().lower()
            for n in nurses
            if getattr(n, "user", None) and getattr(n.user, "email", None)
        }
        codes = {
            n.nurse_code.strip().lower()
            for n in nurses
            if getattr(n, "nurse_code", None)
        }
        match_clauses = []
        if emails:
            match_clauses.append(func.lower(Staff.email).in_(emails))
        if codes:
            match_clauses.append(func.lower(Staff.staff_code).in_(codes))
        if not match_clauses:
            return {}

        query = (
            select(Staff)
            .options(selectinload(Staff.department), selectinload(Staff.role))
            .where(Staff.is_deleted.is_(False), or_(*match_clauses))
        )
        h_ids = {n.hospital_id for n in nurses if n.hospital_id is not None}
        if len(h_ids) == 1:
            query = query.where(Staff.hospital_id == next(iter(h_ids)))
        elif len(h_ids) > 1:
            query = query.where(Staff.hospital_id.in_(h_ids))

        result = await self.db.execute(query)
        staff_rows = list(result.scalars().all())
        by_email: dict[tuple[int | None, str], object] = {}
        by_code: dict[tuple[int | None, str], object] = {}
        for st in staff_rows:
            if st.email:
                by_email[(st.hospital_id, st.email.strip().lower())] = st
            if st.staff_code:
                by_code[(st.hospital_id, st.staff_code.strip().lower())] = st

        staff_map: dict[int, object] = {}
        for n in nurses:
            n_email = n.user.email.strip().lower() if getattr(n, "user", None) and n.user.email else None
            n_code = n.nurse_code.strip().lower() if n.nurse_code else None
            matched = None
            if n_email:
                matched = by_email.get((n.hospital_id, n_email)) or next(
                    (st for (hid, em), st in by_email.items() if em == n_email and (n.hospital_id is None or hid == n.hospital_id)),
                    None,
                )
            if not matched and n_code:
                matched = by_code.get((n.hospital_id, n_code)) or next(
                    (st for (hid, cd), st in by_code.items() if cd == n_code and (n.hospital_id is None or hid == n.hospital_id)),
                    None,
                )
            if matched:
                staff_map[n.id] = matched
        return staff_map

    async def get_by_staff_id_with_details(
        self, staff_id: int, hospital_id: int | None = None
    ) -> tuple[Nurse | None, object | None]:
        from app.models.staff_model import Staff

        staff_query = (
            select(Staff)
            .options(selectinload(Staff.department), selectinload(Staff.role))
            .where(Staff.id == staff_id, Staff.is_deleted.is_(False))
        )
        if hospital_id is not None:
            staff_query = staff_query.where(Staff.hospital_id == hospital_id)
        staff_res = await self.db.execute(staff_query)
        staff = staff_res.scalar_one_or_none()
        if not staff or not hasattr(staff, "staff_code"):
            return None, None

        nurse = None
        if staff.email:
            q_email = (
                select(Nurse)
                .join(User, Nurse.user_id == User.id)
                .options(
                    selectinload(Nurse.user).selectinload(User.role),
                    selectinload(Nurse.department),
                )
                .where(func.lower(User.email) == staff.email.strip().lower())
            )
            if hospital_id is not None:
                q_email = q_email.where(Nurse.hospital_id == hospital_id)
            elif staff.hospital_id is not None:
                q_email = q_email.where(Nurse.hospital_id == staff.hospital_id)
            res = await self.db.execute(q_email)
            nurse = res.scalars().first()

        if not nurse and staff.staff_code:
            q_code = (
                select(Nurse)
                .options(
                    selectinload(Nurse.user).selectinload(User.role),
                    selectinload(Nurse.department),
                )
                .where(func.lower(Nurse.nurse_code) == staff.staff_code.strip().lower())
            )
            if hospital_id is not None:
                q_code = q_code.where(Nurse.hospital_id == hospital_id)
            elif staff.hospital_id is not None:
                q_code = q_code.where(Nurse.hospital_id == staff.hospital_id)
            res = await self.db.execute(q_code)
            nurse = res.scalars().first()

        return nurse, staff

    async def get_by_license(self, license_number: str) -> Nurse | None:
        result = await self.db.execute(
            select(Nurse).where(Nurse.license_number == license_number)
        )
        return result.scalar_one_or_none()

    async def get_staff_schedules(
        self, staff_id: int, active_only: bool = False
    ) -> list[object]:
        from app.models.staff_model import StaffSchedule

        query = select(StaffSchedule).where(StaffSchedule.staff_id == staff_id)
        if active_only:
            query = query.where(StaffSchedule.is_active.is_(True))
        query = query.order_by(StaffSchedule.day_of_week.asc(), StaffSchedule.start_time.asc())
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_staff_schedule_by_id(
        self, schedule_id: int, staff_id: int | None = None
    ) -> object | None:
        from app.models.staff_model import StaffSchedule

        query = select(StaffSchedule).where(StaffSchedule.id == schedule_id)
        if staff_id is not None:
            query = query.where(StaffSchedule.staff_id == staff_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_by_user_id(self, user_id: int) -> Nurse | None:
        result = await self.db.execute(
            select(Nurse).options(selectinload(Nurse.user)).where(Nurse.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def get_by_code(self, nurse_code: str) -> Nurse | None:
        result = await self.db.execute(select(Nurse).where(Nurse.nurse_code == nurse_code))
        return result.scalar_one_or_none()

    def _search_filter(self, q: str):
        pattern = f"%{q.lower()}%"
        return or_(
            func.lower(Nurse.nurse_code).like(pattern),
            func.lower(Nurse.license_number).like(pattern),
            func.lower(func.coalesce(Nurse.shift, "")).like(pattern),
            func.lower(func.coalesce(Department.department_name, "")).like(pattern),
            func.lower(func.coalesce(User.full_name, "")).like(pattern),
            func.lower(func.coalesce(User.email, "")).like(pattern),
            func.lower(func.coalesce(User.phone, "")).like(pattern),
        )

    async def search(self, q: str, skip: int | None = 0, limit: int | None = 20, hospital_id: int | None = None) -> list[Nurse]:
        query = self._base_query(hospital_id=hospital_id).where(self._search_filter(q))
        if skip is not None and limit is not None:
            query = query.offset(skip).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().unique().all())

    async def count_search(self, q: str, hospital_id: int | None = None) -> int:
        query = (
            select(func.count(func.distinct(Nurse.id)))
            .select_from(Nurse)
            .outerjoin(Nurse.department)
            .outerjoin(Nurse.user)
            .where(self._search_filter(q))
        )
        if hospital_id is not None:
            query = query.where(Nurse.hospital_id == hospital_id)
        return await self.db.scalar(query) or 0

    async def create(self, nurse: Nurse) -> Nurse:
        self.db.add(nurse)
        await self.db.flush()
        await self.db.refresh(nurse)
        return nurse

    async def update(self, nurse: Nurse) -> Nurse:
        await self.db.flush()
        await self.db.refresh(nurse)
        return nurse

    async def delete(self, nurse: Nurse) -> None:
        await self.db.delete(nurse)
        await self.db.flush()


class NurseShiftRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _apply_filters(
        self,
        query,
        nurse_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        shift_name: str | None = None,
    ):
        query = query.where(NurseShift.nurse_id == nurse_id)
        if start_date is not None:
            query = query.where(NurseShift.shift_date >= start_date)
        if end_date is not None:
            query = query.where(NurseShift.shift_date <= end_date)
        if shift_name is not None:
            query = query.where(NurseShift.shift_name == shift_name)
        return query

    async def list_by_nurse(
        self,
        nurse_id: int,
        skip: int = 0,
        limit: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        shift_name: str | None = None,
        sort_by: str = "shift_date",
        sort_order: str = "desc",
    ) -> list[NurseShift]:
        query = select(NurseShift)
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            shift_name=shift_name,
        )
        column = getattr(NurseShift, sort_by, NurseShift.shift_date)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_by_nurse(
        self,
        nurse_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        shift_name: str | None = None,
    ) -> int:
        query = select(func.count(NurseShift.id))
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            shift_name=shift_name,
        )
        return await self.db.scalar(query) or 0

    async def create(self, shift: NurseShift) -> NurseShift:
        self.db.add(shift)
        await self.db.flush()
        await self.db.refresh(shift)
        return shift

    async def get_by_id(self, shift_id: int) -> NurseShift | None:
        result = await self.db.execute(select(NurseShift).where(NurseShift.id == shift_id))
        return result.scalar_one_or_none()

    async def get_by_id_for_nurse(self, shift_id: int, nurse_id: int) -> NurseShift | None:
        result = await self.db.execute(
            select(NurseShift).where(
                NurseShift.id == shift_id,
                NurseShift.nurse_id == nurse_id,
            )
        )
        return result.scalar_one_or_none()

    async def update(self, shift: NurseShift) -> NurseShift:
        await self.db.flush()
        await self.db.refresh(shift)
        return shift

    async def get_latest_by_nurse(self, nurse_id: int) -> NurseShift | None:
        result = await self.db.execute(
            select(NurseShift)
            .where(NurseShift.nurse_id == nurse_id)
            .order_by(NurseShift.shift_date.desc(), NurseShift.start_time.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()


class NurseAttendanceRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _apply_filters(
        self,
        query,
        nurse_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
    ):
        query = query.where(NurseAttendance.nurse_id == nurse_id)
        if start_date is not None:
            query = query.where(NurseAttendance.attendance_date >= start_date)
        if end_date is not None:
            query = query.where(NurseAttendance.attendance_date <= end_date)
        if status is not None:
            query = query.where(NurseAttendance.status == status)
        return query

    async def list_by_nurse(
        self,
        nurse_id: int,
        skip: int = 0,
        limit: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
        sort_by: str = "attendance_date",
        sort_order: str = "desc",
    ) -> list[NurseAttendance]:
        query = select(NurseAttendance)
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            status=status,
        )
        column = getattr(NurseAttendance, sort_by, NurseAttendance.attendance_date)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_by_nurse(
        self,
        nurse_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
    ) -> int:
        query = select(func.count(NurseAttendance.id))
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            status=status,
        )
        return await self.db.scalar(query) or 0

    async def create(self, attendance: NurseAttendance) -> NurseAttendance:
        self.db.add(attendance)
        await self.db.flush()
        await self.db.refresh(attendance)
        return attendance

    async def get_by_date(self, nurse_id: int, attendance_date: date) -> NurseAttendance | None:
        result = await self.db.execute(
            select(NurseAttendance)
            .where(
                NurseAttendance.nurse_id == nurse_id,
                NurseAttendance.attendance_date == attendance_date,
            )
            .order_by(NurseAttendance.id.desc())
            .limit(1)
        )
        return result.scalars().first()

    async def list_open_checked_in(self, nurse_id: int | None = None) -> list[NurseAttendance]:
        query = select(NurseAttendance).where(
            NurseAttendance.check_in_time.is_not(None),
            NurseAttendance.check_out_time.is_(None),
        )
        if nurse_id is not None:
            query = query.where(NurseAttendance.nurse_id == nurse_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def update(self, attendance: NurseAttendance) -> NurseAttendance:
        await self.db.flush()
        await self.db.refresh(attendance)
        return attendance



class NurseHandoverNoteRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _apply_filters(
        self,
        query,
        nurse_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
        shift_id: int | None = None,
        staff_schedule_id: int | None = None,
    ):
        query = query.where(NurseHandoverNote.nurse_id == nurse_id)
        if start_date is not None:
            query = query.where(NurseHandoverNote.handover_date >= start_date)
        if end_date is not None:
            query = query.where(NurseHandoverNote.handover_date <= end_date)
        if status is not None:
            query = query.where(NurseHandoverNote.status == status)
        if shift_id is not None:
            query = query.where(NurseHandoverNote.shift_id == shift_id)
        if staff_schedule_id is not None:
            query = query.where(NurseHandoverNote.staff_schedule_id == staff_schedule_id)
        return query

    async def list_by_nurse(
        self,
        nurse_id: int,
        skip: int = 0,
        limit: int = 20,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
        shift_id: int | None = None,
        staff_schedule_id: int | None = None,
        sort_by: str = "handover_date",
        sort_order: str = "desc",
    ) -> list[NurseHandoverNote]:
        query = select(NurseHandoverNote).options(selectinload(NurseHandoverNote.staff_schedule))
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            status=status,
            shift_id=shift_id,
            staff_schedule_id=staff_schedule_id,
        )
        column = getattr(NurseHandoverNote, sort_by, NurseHandoverNote.handover_date)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_by_nurse(
        self,
        nurse_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        status: str | None = None,
        shift_id: int | None = None,
        staff_schedule_id: int | None = None,
    ) -> int:
        query = select(func.count(NurseHandoverNote.id))
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            start_date=start_date,
            end_date=end_date,
            status=status,
            shift_id=shift_id,
            staff_schedule_id=staff_schedule_id,
        )
        return await self.db.scalar(query) or 0

    async def get_by_id(self, note_id: int, nurse_id: int) -> NurseHandoverNote | None:
        result = await self.db.execute(
            select(NurseHandoverNote)
            .options(selectinload(NurseHandoverNote.staff_schedule))
            .where(
                NurseHandoverNote.id == note_id,
                NurseHandoverNote.nurse_id == nurse_id,
            )
        )
        return result.scalar_one_or_none()

    async def create(self, note: NurseHandoverNote) -> NurseHandoverNote:
        self.db.add(note)
        await self.db.flush()
        await self.db.refresh(note)
        return note

    async def update(self, note: NurseHandoverNote) -> NurseHandoverNote:
        await self.db.flush()
        await self.db.refresh(note)
        return note

    async def get_by_id_scoped(self, note_id: int) -> NurseHandoverNote | None:
        query = (
            select(NurseHandoverNote)
            .options(
                selectinload(NurseHandoverNote.nurse).selectinload(Nurse.user),
                selectinload(NurseHandoverNote.incoming_nurse).selectinload(Nurse.user),
                selectinload(NurseHandoverNote.patient),
                selectinload(NurseHandoverNote.shift),
                selectinload(NurseHandoverNote.staff_schedule),
            )
            .where(NurseHandoverNote.id == note_id)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_handover_audit_logs(self, note_id: int):
        from app.models.audit_log_model import AuditLog
        query = (
            select(AuditLog)
            .where(
                AuditLog.resource == "nurse_handover_notes",
                AuditLog.resource_id == str(note_id),
            )
            .order_by(AuditLog.created_at.asc())
        )
        result = await self.db.execute(query)
        return list(result.scalars().unique().all())


def _normalize_blood_group(bg: str | None) -> str | None:
    if bg is None:
        return None
    cleaned = bg.strip()
    if not cleaned:
        return None
    # Handle unencoded '+' in query parameters (which ASGI/Starlette decodes to trailing space, e.g. 'O ' -> 'O+')
    if bg.rstrip() != bg and cleaned.upper() in {"A", "B", "AB", "O"}:
        return f"{cleaned.upper()}+"
    return cleaned


class NursePatientAssignmentRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_query(
        self,
        nurse_id: int,
        status: str | None = None,
        gender: str | None = None,
        blood_group: str | None = None,
    ):
        query = (
            select(Patient)
            .join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id,
            )
            .where(
                NursePatientAssignment.nurse_id == nurse_id,
                Patient.is_deleted.is_(False),
            )
        )
        if status is not None:
            query = query.where(NursePatientAssignment.status == status)
        if gender is not None and gender.strip():
            query = query.where(func.lower(Patient.gender) == gender.strip().lower())
        normalized_bg = _normalize_blood_group(blood_group)
        if normalized_bg:
            query = query.where(func.lower(Patient.blood_group) == normalized_bg.lower())
        return query

    async def list_patients_by_nurse(
        self,
        nurse_id: int,
        skip: int = 0,
        limit: int = 20,
        status: str | None = None,
        gender: str | None = None,
        blood_group: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> list[Patient]:
        query = self._base_query(
            nurse_id,
            status=status,
            gender=gender,
            blood_group=blood_group,
        )
        column = getattr(Patient, sort_by, Patient.created_at)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_patients_by_nurse(
        self,
        nurse_id: int,
        status: str | None = None,
        gender: str | None = None,
        blood_group: str | None = None,
    ) -> int:
        query = (
            select(func.count(Patient.id))
            .join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id,
            )
            .where(
                NursePatientAssignment.nurse_id == nurse_id,
                Patient.is_deleted.is_(False),
            )
        )
        if status is not None:
            query = query.where(NursePatientAssignment.status == status)
        if gender is not None and gender.strip():
            query = query.where(func.lower(Patient.gender) == gender.strip().lower())
        normalized_bg = _normalize_blood_group(blood_group)
        if normalized_bg:
            query = query.where(func.lower(Patient.blood_group) == normalized_bg.lower())
        return await self.db.scalar(query) or 0

    async def get_patient_by_id(self, patient_id: int) -> Patient | None:
        result = await self.db.execute(
            select(Patient).where(
                Patient.id == patient_id,
                Patient.is_deleted.is_(False),
            )
        )
        return result.scalar_one_or_none()

    async def get_assigned_patient(
        self, nurse_id: int, patient_id: int
    ) -> tuple[Patient, NursePatientAssignment] | None:
        result = await self.db.execute(
            select(Patient, NursePatientAssignment)
            .join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id,
            )
            .where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.patient_id == patient_id,
                Patient.is_deleted.is_(False),
            )
        )
        row = result.one_or_none()
        return row

    def _status_base_query(
        self,
        nurse_id: int,
        assignment_status: str | None = None,
        patient_status: str | None = None,
    ):
        query = (
            select(Patient, NursePatientAssignment)
            .join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id,
            )
            .where(
                NursePatientAssignment.nurse_id == nurse_id,
                Patient.is_deleted.is_(False),
            )
        )
        if assignment_status is not None:
            query = query.where(NursePatientAssignment.status == assignment_status)
        if patient_status is not None:
            query = query.where(NursePatientAssignment.patient_status == patient_status)
        return query

    async def list_patient_statuses_by_nurse(
        self,
        nurse_id: int,
        skip: int = 0,
        limit: int = 20,
        assignment_status: str | None = None,
        patient_status: str | None = None,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
    ) -> list[tuple[Patient, NursePatientAssignment]]:
        query = self._status_base_query(nurse_id, assignment_status, patient_status)
        assignment_fields = {"patient_status", "status", "notes", "updated_at", "created_at"}
        if sort_by in assignment_fields:
            column = getattr(NursePatientAssignment, sort_by, NursePatientAssignment.updated_at)
        else:
            column = getattr(Patient, sort_by, Patient.first_name)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.all())

    async def count_patient_statuses_by_nurse(
        self,
        nurse_id: int,
        assignment_status: str | None = None,
        patient_status: str | None = None,
    ) -> int:
        query = (
            select(func.count(Patient.id))
            .join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id,
            )
            .where(
                NursePatientAssignment.nurse_id == nurse_id,
                Patient.is_deleted.is_(False),
            )
        )
        if assignment_status is not None:
            query = query.where(NursePatientAssignment.status == assignment_status)
        if patient_status is not None:
            query = query.where(NursePatientAssignment.patient_status == patient_status)
        return await self.db.scalar(query) or 0

    async def create(self, assignment: NursePatientAssignment) -> NursePatientAssignment:
        self.db.add(assignment)
        await self.db.flush()
        await self.db.refresh(assignment)
        return assignment

    async def get_active_assignment(self, nurse_id: int, patient_id: int) -> NursePatientAssignment | None:
        result = await self.db.execute(
            select(NursePatientAssignment).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.patient_id == patient_id,
                NursePatientAssignment.status == "Active"
            )
        )
        return result.scalar_one_or_none()

    async def deactivate_assignments_for_patient(self, patient_id: int) -> None:
        from sqlalchemy import update
        await self.db.execute(
            update(NursePatientAssignment)
            .where(
                NursePatientAssignment.patient_id == patient_id,
                func.lower(func.trim(NursePatientAssignment.status)) == "active",
            )
            .values(status="Inactive", patient_status="Discharged")
        )
        await self.db.flush()

    async def get_discharged_patient_ids(self, patient_ids: list[int] | set[int]) -> set[int]:
        """Resolve which patient IDs are currently discharged across patient, assignment, bed, appointment, and discharge records."""
        ids = list({pid for pid in patient_ids if pid is not None})
        if not ids:
            return set()

        from app.models.appointment_model import Appointment
        from app.models.bed_allocation_model import Bed
        from app.models.discharge_model import Discharge

        discharged: set[int] = set()

        # 1. Check Patient.status directly
        pat_res = await self.db.execute(
            select(Patient.id).where(
                Patient.id.in_(ids),
                Patient.is_deleted.is_(False),
                func.lower(func.trim(Patient.status)) == "discharged",
            )
        )
        discharged.update(pat_res.scalars().all())

        remaining = [pid for pid in ids if pid not in discharged]
        if not remaining:
            return discharged

        # 2. Check latest active nurse assignment clinical status
        assign_res = await self.db.execute(
            select(NursePatientAssignment.patient_id, NursePatientAssignment.patient_status)
            .where(
                NursePatientAssignment.patient_id.in_(remaining),
                func.lower(func.trim(NursePatientAssignment.status)) == "active",
            )
            .order_by(NursePatientAssignment.id.desc())
        )
        seen_assign: set[int] = set()
        for pid, p_status in assign_res.all():
            if pid in seen_assign:
                continue
            seen_assign.add(pid)
            if p_status and p_status.strip().lower() == "discharged":
                discharged.add(pid)

        remaining = [pid for pid in remaining if pid not in discharged]
        if not remaining:
            return discharged

        # 3. Check active bed occupancy (patients currently holding an Occupied/Reserved bed are actively admitted)
        bed_res = await self.db.execute(
            select(Bed.patient_id).where(
                Bed.patient_id.in_(remaining),
                func.lower(func.trim(Bed.status)).in_(["occupied", "reserved"]),
            )
        )
        occupied_bed_pids = set(bed_res.scalars().all())

        # 4. Check latest admission-lifecycle appointment status per patient ('admitted' or 'discharged' only,
        # so newer non-IPD/follow-up appointments like 'Not Recommended' do not mask prior discharge records)
        appt_res = await self.db.execute(
            select(Appointment.patient_id, Appointment.id, Appointment.admission_status)
            .where(
                Appointment.patient_id.in_(remaining),
                func.lower(func.trim(Appointment.admission_status)).in_(["admitted", "discharged"]),
            )
            .order_by(Appointment.id.desc())
        )
        latest_adm_by_patient: dict[int, tuple[int, str]] = {}
        for pid, appt_id, adm_status in appt_res.all():
            if pid not in latest_adm_by_patient:
                latest_adm_by_patient[pid] = (appt_id, (adm_status or "").strip().lower())

        # 5. Check completed discharge records (latest DISCHARGED record per patient)
        dis_res = await self.db.execute(
            select(Discharge.patient_id, Discharge.appointment_id)
            .where(
                Discharge.patient_id.in_(remaining),
                func.upper(func.trim(Discharge.discharge_status)) == "DISCHARGED",
            )
            .order_by(Discharge.id.desc())
        )
        latest_discharged_appt_by_patient: dict[int, int | None] = {}
        for pid, dis_appt_id in dis_res.all():
            if pid not in latest_discharged_appt_by_patient:
                latest_discharged_appt_by_patient[pid] = dis_appt_id

        for pid in remaining:
            latest_adm = latest_adm_by_patient.get(pid)
            has_completed_discharge = pid in latest_discharged_appt_by_patient
            dis_appt_id = latest_discharged_appt_by_patient.get(pid)

            if latest_adm is not None:
                adm_appt_id, adm_norm = latest_adm
                if adm_norm == "discharged":
                    if pid not in occupied_bed_pids:
                        discharged.add(pid)
                elif adm_norm == "admitted":
                    if has_completed_discharge and dis_appt_id is not None and dis_appt_id >= adm_appt_id:
                        discharged.add(pid)
            elif has_completed_discharge and pid not in occupied_bed_pids:
                discharged.add(pid)

        return discharged

    async def is_patient_discharged(self, patient_id: int) -> bool:
        return patient_id in await self.get_discharged_patient_ids([patient_id])


class NurseNotificationRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _apply_filters(
        self,
        query,
        nurse_id: int,
        status: str = "Active",
        notification_type: str | None = None,
        priority: str | None = None,
    ):
        query = query.where(NurseNotification.nurse_id == nurse_id)
        if status is not None:
            query = query.where(NurseNotification.status == status)
        if notification_type is not None:
            types = [t.strip() for t in notification_type.split(",") if t.strip()]
            if types:
                if len(types) == 1:
                    query = query.where(NurseNotification.notification_type == types[0])
                else:
                    query = query.where(NurseNotification.notification_type.in_(types))
        if priority is not None:
            query = query.where(NurseNotification.priority == priority)
        return query

    async def list_by_nurse(
        self,
        nurse_id: int,
        skip: int = 0,
        limit: int = 20,
        status: str = "Active",
        notification_type: str | None = None,
        priority: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> list[NurseNotification]:
        query = select(NurseNotification)
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            status=status,
            notification_type=notification_type,
            priority=priority,
        )
        column = getattr(NurseNotification, sort_by, NurseNotification.created_at)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_by_nurse(
        self,
        nurse_id: int,
        status: str = "Active",
        notification_type: str | None = None,
        priority: str | None = None,
    ) -> int:
        query = select(func.count(NurseNotification.id))
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            status=status,
            notification_type=notification_type,
            priority=priority,
        )
        return await self.db.scalar(query) or 0


class NursePatientVitalRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, vital: PatientVital) -> PatientVital:
        self.db.add(vital)
        await self.db.flush()
        await self.db.refresh(vital)
        return vital

    async def get_by_id(self, vital_id: int) -> PatientVital | None:
        from sqlalchemy import select
        stmt = select(PatientVital).where(PatientVital.id == vital_id)
        res = await self.db.execute(stmt)
        return res.scalar_one_or_none()

    async def update(self, vital: PatientVital) -> PatientVital:
        await self.db.flush()
        await self.db.refresh(vital)
        return vital

    def _apply_filters(
        self,
        query,
        patient_id: int,
        search: str | None = None,
        status: str | None = None,
    ):
        from sqlalchemy import and_, cast, func, or_, not_, Float, Integer, String
        from app.models.nurse_model import Nurse
        from app.models.user_model import User

        query = query.where(PatientVital.patient_id == patient_id)

        # Portable Blood Pressure expressions matching Python float() validation (supports SQLite and MySQL)
        clean_bp = func.trim(func.coalesce(PatientVital.blood_pressure, ""))
        slash_count = func.length(clean_bp) - func.length(func.replace(clean_bp, "/", ""))
        slash_pos = func.instr(clean_bp, "/")
        has_exact_one_slash = slash_count == 1
        has_sys_and_dia = and_(slash_pos > 1, slash_pos < func.length(clean_bp))

        # POSIX-compatible regex matching Python float() format with optional whitespace
        bp_pattern = r"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?\s*/\s*[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$"
        bp_valid_format = and_(has_exact_one_slash, has_sys_and_dia, clean_bp.regexp_match(bp_pattern))

        sys_raw = func.trim(func.substr(clean_bp, 1, slash_pos - 1))
        dia_raw = func.trim(func.substr(clean_bp, slash_pos + 1))

        sys_val = cast(sys_raw, Float)
        dia_val = cast(dia_raw, Float)

        bp_normal = and_(
            bp_valid_format,
            sys_val >= 90.0,
            sys_val <= 120.0,
            dia_val >= 60.0,
            dia_val <= 80.0,
        )

        bp_abnormal = or_(
            not_(bp_valid_format),
            sys_val < 90.0,
            sys_val > 120.0,
            dia_val < 60.0,
            dia_val > 80.0,
        )

        numeric_normal = and_(
            PatientVital.temperature >= 36.5,
            PatientVital.temperature <= 37.5,
            PatientVital.pulse_rate >= 60,
            PatientVital.pulse_rate <= 100,
            PatientVital.oxygen_saturation >= 95.0,
            PatientVital.oxygen_saturation <= 100.0,
        )

        numeric_abnormal = or_(
            PatientVital.temperature < 36.5,
            PatientVital.temperature > 37.5,
            PatientVital.pulse_rate < 60,
            PatientVital.pulse_rate > 100,
            PatientVital.oxygen_saturation < 95.0,
            PatientVital.oxygen_saturation > 100.0,
        )

        # Full vital classification matching calculate_vital_status() NULL semantics:
        # In Python, if blood_pressure is None, the BP check is skipped (evaluated as normal if numeric vitals are normal).
        vital_normal = and_(numeric_normal, or_(PatientVital.blood_pressure.is_(None), bp_normal))
        vital_abnormal = or_(numeric_abnormal, and_(PatientVital.blood_pressure.is_not(None), bp_abnormal))

        if search and str(search).strip():
            term = f"%{str(search).strip().lower()}%"
            raw_s = str(search).strip().lower()

            conditions = [
                func.lower(PatientVital.notes).like(term),
                func.lower(PatientVital.blood_pressure).like(term),
                func.lower(User.full_name).like(term),
                cast(PatientVital.temperature, String).like(term),
                cast(PatientVital.pulse_rate, String).like(term),
                cast(PatientVital.oxygen_saturation, String).like(term),
            ]

            if "abnormal" in raw_s:
                conditions.append(vital_abnormal)
            elif "normal" in raw_s:
                conditions.append(vital_normal)

            query = (
                query.outerjoin(Nurse, PatientVital.nurse_id == Nurse.id)
                .outerjoin(User, Nurse.user_id == User.id)
                .where(or_(*conditions))
            )

        if status and str(status).strip():
            raw_st = str(status).strip().lower()
            if raw_st == "abnormal":
                query = query.where(vital_abnormal)
            elif raw_st == "normal":
                query = query.where(vital_normal)

        return query

    async def list_by_patient_id(
        self,
        patient_id: int,
        skip: int = 0,
        limit: int = 20,
        search: str | None = None,
        status: str | None = None,
    ) -> list[PatientVital]:
        from sqlalchemy import select
        stmt = select(PatientVital)
        stmt = self._apply_filters(stmt, patient_id=patient_id, search=search, status=status)
        stmt = stmt.order_by(PatientVital.recorded_at.desc()).offset(skip).limit(limit)
        res = await self.db.execute(stmt)
        return list(res.scalars().all())

    async def count_by_patient_id(
        self,
        patient_id: int,
        search: str | None = None,
        status: str | None = None,
    ) -> int:
        from sqlalchemy import select, func
        stmt = select(func.count(PatientVital.id))
        stmt = self._apply_filters(stmt, patient_id=patient_id, search=search, status=status)
        return await self.db.scalar(stmt) or 0


class NurseTaskRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _apply_filters(
        self,
        query,
        nurse_id: int | None = None,
        due_date: date | None = None,
        patient_id: int | None = None,
        status: str | None = None,
        priority: str | None = None,
        search: str | None = None,
        staff_schedule_id: int | None = None,
        hospital_id: int | None = None,
    ):
        from sqlalchemy import func, or_
        from app.models.patient_model import Patient
        if nurse_id is not None:
            query = query.where(NurseTask.nurse_id == nurse_id)
        if hospital_id is not None:
            query = query.join(Nurse, NurseTask.nurse_id == Nurse.id).where(Nurse.hospital_id == hospital_id)
        if due_date is not None:
            query = query.where(NurseTask.due_date == due_date)
        if patient_id is not None:
            query = query.where(NurseTask.patient_id == patient_id)
        if status is not None:
            query = query.where(NurseTask.status == status)
        if priority is not None:
            query = query.where(NurseTask.priority == priority)
        if staff_schedule_id is not None:
            query = query.where(NurseTask.staff_schedule_id == staff_schedule_id)
        if search and str(search).strip():
            term = f"%{str(search).strip().lower()}%"
            query = query.outerjoin(Patient, NurseTask.patient_id == Patient.id).where(
                or_(
                    func.lower(NurseTask.title).like(term),
                    func.lower(NurseTask.description).like(term),
                    func.lower(Patient.first_name).like(term),
                    func.lower(Patient.last_name).like(term),
                    func.lower(Patient.patient_code).like(term),
                    func.lower(func.concat(Patient.first_name, " ", Patient.last_name)).like(term),
                )
            )
        return query

    async def list_by_nurse(
        self,
        nurse_id: int | None = None,
        due_date: date | None = None,
        skip: int = 0,
        limit: int = 20,
        patient_id: int | None = None,
        status: str | None = None,
        priority: str | None = None,
        sort_by: str = "due_date",
        sort_order: str = "asc",
        search: str | None = None,
        staff_schedule_id: int | None = None,
        hospital_id: int | None = None,
    ) -> list[NurseTask]:
        query = select(NurseTask).options(selectinload(NurseTask.staff_schedule))
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            due_date=due_date,
            patient_id=patient_id,
            status=status,
            priority=priority,
            search=search,
            staff_schedule_id=staff_schedule_id,
            hospital_id=hospital_id,
        )
        column = getattr(NurseTask, sort_by, NurseTask.due_date)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_by_nurse(
        self,
        nurse_id: int | None = None,
        due_date: date | None = None,
        patient_id: int | None = None,
        status: str | None = None,
        priority: str | None = None,
        search: str | None = None,
        staff_schedule_id: int | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count(NurseTask.id))
        query = self._apply_filters(
            query,
            nurse_id=nurse_id,
            due_date=due_date,
            patient_id=patient_id,
            status=status,
            priority=priority,
            search=search,
            staff_schedule_id=staff_schedule_id,
            hospital_id=hospital_id,
        )
        return await self.db.scalar(query) or 0

    async def get_by_id(self, task_id: int, nurse_id: int) -> NurseTask | None:
        result = await self.db.execute(
            select(NurseTask)
            .options(selectinload(NurseTask.staff_schedule))
            .where(
                NurseTask.id == task_id,
                NurseTask.nurse_id == nurse_id,
            )
        )
        return result.scalar_one_or_none()

    async def update(self, task: NurseTask) -> NurseTask:
        await self.db.flush()
        await self.db.refresh(task)
        return task

    async def create(self, task: NurseTask) -> NurseTask:
        self.db.add(task)
        await self.db.flush()
        await self.db.refresh(task)
        return task


class NursePatientLabTestRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_query(
        self,
        patient_id: int,
        status: str | None = None,
        hospital_id: int | None = None,
    ):
        query = (
            select(TestOrder)
            .where(
                TestOrder.patient_id == patient_id,
                TestOrder.is_deleted.is_(False),
                TestOrder.status != LabOrderStatus.CANCELLED,
            )
            .options(
                selectinload(TestOrder.lab_test),
                selectinload(TestOrder.doctor).selectinload(Doctor.department),
                selectinload(TestOrder.reports),
                selectinload(TestOrder.results),
            )
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        if status == "Pending":
            query = query.where(TestOrder.status != LabOrderStatus.COMPLETED)
        elif status == "Completed":
            query = query.where(TestOrder.status == LabOrderStatus.COMPLETED)
        return query

    async def list_by_patient(
        self,
        patient_id: int,
        skip: int = 0,
        limit: int = 20,
        status: str | None = None,
        sort_by: str = "ordered_at",
        sort_order: str = "desc",
        hospital_id: int | None = None,
    ) -> list[TestOrder]:
        query = self._base_query(patient_id, status, hospital_id=hospital_id)
        column = getattr(TestOrder, sort_by, TestOrder.ordered_at)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().unique().all())

    async def count_by_patient(
        self,
        patient_id: int,
        status: str | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count(TestOrder.id)).where(
            TestOrder.patient_id == patient_id,
            TestOrder.is_deleted.is_(False),
            TestOrder.status != LabOrderStatus.CANCELLED,
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        if status == "Pending":
            query = query.where(TestOrder.status != LabOrderStatus.COMPLETED)
        elif status == "Completed":
            query = query.where(TestOrder.status == LabOrderStatus.COMPLETED)
        return await self.db.scalar(query) or 0
