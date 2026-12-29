from datetime import date
from sqlalchemy import func, or_, select, cast, String, case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.appointment_model import Appointment
from app.models.patient_model import FamilyMember, Patient, PatientDocument


class PatientRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_query(
        self,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
        doctor_id: int | None = None,
        referred_by_id: int | None = None,
    ):
        query = (
            select(Patient)
            .options(
                selectinload(Patient.referrer),
                selectinload(Patient.assigned_doctor),
            )
            .where(Patient.is_deleted.is_(False))
        )
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)
        if allowed_patient_ids is not None:
            query = query.where(Patient.id.in_(allowed_patient_ids))
        if nurse_id is not None:
            from app.models.nurse_model import NursePatientAssignment
            query = query.join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id
            ).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.status == "Active"
            )
        if doctor_id is not None:
            query = query.where(
                select(Appointment.id)
                .where(
                    Appointment.patient_id == Patient.id,
                    Appointment.doctor_id == doctor_id,
                )
                .exists()
            )
        if referred_by_id is not None:
            query = query.where(Patient.referred_by_id == referred_by_id)
        return query

    async def list_all(
        self,
        skip: int = 0,
        limit: int | None = 20,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        start_date: date | None = None,
        end_date: date | None = None,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
        doctor_id: int | None = None,
        status: str | None = None,
        blood_group: str | None = None,
        gender: str | None = None,
        search: str | None = None,
        referred_by_id: int | None = None,
    ) -> list[Patient]:
        from datetime import datetime, time
        query = self._base_query(
            nurse_id=nurse_id,
            allowed_patient_ids=allowed_patient_ids,
            hospital_id=hospital_id,
            doctor_id=doctor_id,
            referred_by_id=referred_by_id,
        )
        if start_date:
            start_dt = datetime.combine(start_date, time.min)
            query = query.where(Patient.created_at >= start_dt)
        if end_date:
            end_dt = datetime.combine(end_date, time.max)
            query = query.where(Patient.created_at <= end_dt)
        if status and status.strip():
            query = query.where(func.lower(Patient.status) == status.strip().lower())
        if blood_group and blood_group.strip():
            query = query.where(func.upper(Patient.blood_group) == blood_group.strip().upper())
        if gender and gender.strip():
            query = query.where(func.lower(Patient.gender) == gender.strip().lower())
        if search and search.strip():
            query = query.where(self._search_filter(search.strip()))

        column = getattr(Patient, sort_by, Patient.created_at)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        if skip:
            query = query.offset(skip)
        if limit is not None:
            query = query.limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def count_all(
        self,
        start_date: date | None = None,
        end_date: date | None = None,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
        doctor_id: int | None = None,
        status: str | None = None,
        blood_group: str | None = None,
        gender: str | None = None,
        search: str | None = None,
        referred_by_id: int | None = None,
    ) -> int:
        from datetime import datetime, time
        query = select(func.count()).select_from(Patient).where(Patient.is_deleted.is_(False))
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)
        if allowed_patient_ids is not None:
            query = query.where(Patient.id.in_(allowed_patient_ids))
        if nurse_id is not None:
            from app.models.nurse_model import NursePatientAssignment
            query = query.join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id
            ).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.status == "Active"
            )
        if doctor_id is not None:
            query = query.where(
                select(Appointment.id)
                .where(
                    Appointment.patient_id == Patient.id,
                    Appointment.doctor_id == doctor_id,
                )
                .exists()
            )
        if start_date:
            start_dt = datetime.combine(start_date, time.min)
            query = query.where(Patient.created_at >= start_dt)
        if end_date:
            end_dt = datetime.combine(end_date, time.max)
            query = query.where(Patient.created_at <= end_dt)
        if status and status.strip():
            query = query.where(func.lower(Patient.status) == status.strip().lower())
        if blood_group and blood_group.strip():
            query = query.where(func.upper(Patient.blood_group) == blood_group.strip().upper())
        if gender and gender.strip():
            query = query.where(func.lower(Patient.gender) == gender.strip().lower())
        if search and search.strip():
            query = query.where(self._search_filter(search.strip()))
        if referred_by_id is not None:
            query = query.where(Patient.referred_by_id == referred_by_id)

        result = await self.db.scalar(query)
        return result or 0

    async def get_by_id(self, patient_id: int, hospital_id: int | None = None) -> Patient | None:
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(Patient.id == patient_id)
        )
        return result.scalar_one_or_none()

    async def get_by_barcode(
        self,
        barcode_number: str,
        hospital_id: int | None = None,
        *,
        exact: bool = False,
    ) -> Patient | None:
        query = self._base_query(hospital_id=hospital_id).options(selectinload(Patient.hospital))
        if exact:
            query = query.where(Patient.barcode_number == barcode_number)
        else:
            query = query.where(func.upper(Patient.barcode_number) == barcode_number.strip().upper())
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_barcode_admission_context(self, patient: Patient) -> dict:
        """
        Resolve active admission, latest discharge state, and current Floor/Room(Ward)/Bed
        using existing Appointment, Bed, Room, Floor, Discharge, Department, and Doctor models.
        """
        from sqlalchemy import desc
        from app.core.constants import AdmissionStatus, BedStatus
        from app.models.bed_allocation_model import Bed, Floor, Room
        from app.models.discharge_model import Discharge

        appt_base = (
            select(Appointment)
            .options(selectinload(Appointment.doctor), selectinload(Appointment.department))
            .where(Appointment.patient_id == patient.id)
        )
        if patient.hospital_id is not None:
            appt_base = appt_base.where(
                or_(Appointment.hospital_id == patient.hospital_id, Appointment.hospital_id.is_(None))
            )

        # 1. Prefer explicitly ADMITTED appointment
        active_appt_res = await self.db.execute(
            appt_base.where(
                func.lower(func.coalesce(Appointment.admission_status, "")) == AdmissionStatus.ADMITTED.lower()
            )
            .order_by(desc(Appointment.id))
            .limit(1)
        )
        active_appt = active_appt_res.scalar_one_or_none()

        # 2. Check latest admission/IPD appointment overall
        latest_adm_res = await self.db.execute(
            appt_base.where(
                or_(
                    Appointment.admission_status.is_not(None),
                    Appointment.admission_number.is_not(None),
                    func.upper(func.coalesce(Appointment.appointment_type, "")) == "IPD",
                )
            )
            .order_by(desc(Appointment.id))
            .limit(1)
        )
        latest_adm_appt = latest_adm_res.scalar_one_or_none()

        # 3. Check latest discharge record
        disc_stmt = (
            select(Discharge)
            .options(
                selectinload(Discharge.doctor),
                selectinload(Discharge.appointment).selectinload(Appointment.doctor),
                selectinload(Discharge.appointment).selectinload(Appointment.department),
            )
            .where(Discharge.patient_id == patient.id)
        )
        if patient.hospital_id is not None:
            disc_stmt = disc_stmt.where(
                or_(Discharge.hospital_id == patient.hospital_id, Discharge.hospital_id.is_(None))
            )
        latest_discharge = (await self.db.execute(disc_stmt.order_by(desc(Discharge.id)).limit(1))).scalar_one_or_none()

        def _doctor_name(doc) -> str | None:
            if not doc:
                return None
            full = f"{getattr(doc, 'first_name', '') or ''} {getattr(doc, 'last_name', '') or ''}".strip()
            return f"Dr. {full}" if full else None

        def _dept_name(dept) -> str | None:
            if not dept:
                return None
            return getattr(dept, "department_name", None) or getattr(dept, "name", None)

        # Validate if active_appt was already finalized as DISCHARGED in Discharge table
        if active_appt and latest_discharge and latest_discharge.appointment_id == active_appt.id:
            if str(latest_discharge.discharge_status or "").upper() == "DISCHARGED":
                active_appt = None

        if active_appt:
            # Query ONLY currently Occupied/Reserved bed assigned to this patient
            bed_stmt = (
                select(Bed, Room, Floor)
                .join(Room, Room.id == Bed.room_id)
                .join(Floor, Floor.id == Room.floor_id)
                .where(
                    Bed.patient_id == patient.id,
                    Bed.status.in_([BedStatus.OCCUPIED.value, BedStatus.RESERVED.value]),
                )
            )
            if patient.hospital_id is not None:
                bed_stmt = bed_stmt.where(
                    or_(Bed.hospital_id == patient.hospital_id, Bed.hospital_id.is_(None))
                )
            bed_row = (await self.db.execute(bed_stmt.limit(1))).first()
            bed, room, floor = bed_row if bed_row else (None, None, None)

            adm_dt = None
            if bed and bed.admission_date:
                adm_dt = bed.admission_date
            elif active_appt.check_in_time:
                adm_dt = active_appt.check_in_time
            elif active_appt.appointment_date:
                adm_dt = active_appt.appointment_date

            return {
                "current_admission_status": "ADMITTED",
                "admission": {
                    "admission_id": active_appt.id,
                    "admission_number": active_appt.admission_number,
                    "admission_date": adm_dt,
                    "department": _dept_name(active_appt.department),
                    "floor_name": floor.name if floor else None,
                    "ward_name": room.name if room else None,
                    "bed_number": bed.name if bed else None,
                    "assigned_doctor": _doctor_name(active_appt.doctor),
                    "admission_status": active_appt.admission_status or AdmissionStatus.ADMITTED,
                },
            }

        # Check discharged state (either latest admission appointment or matching latest discharge record)
        is_appt_discharged = bool(
            latest_adm_appt
            and str(latest_adm_appt.admission_status or "").strip().lower() == AdmissionStatus.DISCHARGED.lower()
        )
        is_disc_discharged = bool(
            latest_discharge
            and str(latest_discharge.discharge_status or "").strip().upper() == "DISCHARGED"
            and (
                not latest_adm_appt
                or not latest_discharge.appointment_id
                or latest_discharge.appointment_id >= latest_adm_appt.id
            )
        )
        if is_appt_discharged or is_disc_discharged:
            ref_appt = latest_adm_appt or (latest_discharge.appointment if latest_discharge else None)
            ref_doc = (ref_appt.doctor if ref_appt else None) or (latest_discharge.doctor if latest_discharge else None)
            ref_dept = ref_appt.department if ref_appt else None
            adm_dt = (
                latest_discharge.admission_date
                if latest_discharge and latest_discharge.admission_date
                else (ref_appt.appointment_date if ref_appt else None)
            )
            return {
                "current_admission_status": "DISCHARGED",
                "admission": {
                    "admission_id": ref_appt.id if ref_appt else (latest_discharge.appointment_id if latest_discharge else None),
                    "admission_number": ref_appt.admission_number if ref_appt else None,
                    "admission_date": adm_dt,
                    "department": _dept_name(ref_dept),
                    "floor_name": None,
                    "ward_name": None,
                    "bed_number": None,
                    "assigned_doctor": _doctor_name(ref_doc),
                    "admission_status": "DISCHARGED",
                },
            }

        return {
            "current_admission_status": "NOT_ADMITTED",
            "admission": None,
        }

    async def get_by_phone(self, phone: str, hospital_id: int | None = None) -> Patient | None:
        from app.utils.phone_utils import indian_mobile_last10

        last10 = indian_mobile_last10(phone)
        if not last10:
            return None
        # Exact match first — prefer account holders (no guardian)
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id)
            .where(Patient.phone == phone)
            .order_by(Patient.guardian_patient_id.is_(None).desc(), Patient.id.asc())
        )
        hit = result.scalars().first()
        if hit:
            return hit
        # Match any stored format ending with same 10 digits
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id)
            .where(Patient.phone.is_not(None))
            .order_by(Patient.guardian_patient_id.is_(None).desc(), Patient.id.asc())
        )
        for patient in result.scalars().all():
            if indian_mobile_last10(patient.phone) == last10:
                return patient
        return None

    async def list_by_phone(self, phone: str, limit: int = 5) -> list[Patient]:
        """All non-deleted patients whose stored phone matches this mobile (max `limit`)."""
        from app.utils.phone_utils import indian_mobile_last10

        last10 = indian_mobile_last10(phone)
        if not last10:
            return []
        result = await self.db.execute(
            self._base_query()
            .where(Patient.phone.is_not(None))
            .order_by(Patient.id.asc())
        )
        matched: dict[int, Patient] = {}
        for patient in result.scalars().all():
            if indian_mobile_last10(patient.phone) == last10:
                matched[patient.id] = patient
                if len(matched) >= limit:
                    break
        return list(matched.values())[:limit]

    async def list_dependents(self, guardian_patient_id: int, hospital_id: int | None = None) -> list[Patient]:
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id)
            .where(Patient.guardian_patient_id == guardian_patient_id)
            .order_by(Patient.id.asc())
        )
        return list(result.scalars().all())

    async def get_by_email(self, email: str, hospital_id: int | None = None) -> Patient | None:
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(Patient.email == email)
        )
        return result.scalar_one_or_none()

    def _search_filter(self, q: str):
        q_clean = q.strip().lower()
        pattern = f"%{q_clean}%"
        concat_name = func.lower(Patient.first_name) + " " + func.lower(Patient.last_name)
        base_filter = or_(
            func.lower(Patient.first_name).like(pattern),
            func.lower(Patient.last_name).like(pattern),
            func.lower(Patient.patient_code).like(pattern),
            func.lower(func.coalesce(Patient.patient_no, "")).like(pattern),
            func.lower(func.coalesce(Patient.barcode_number, "")).like(pattern),
            func.lower(cast(Patient.phone, String)).like(pattern),
            func.lower(cast(Patient.email, String)).like(pattern),
            concat_name.like(pattern),
        )
        
        words = q_clean.split()
        if len(words) > 1:
            from sqlalchemy import and_
            word_filters = []
            for word in words:
                word_pattern = f"%{word}%"
                word_filters.append(
                    or_(
                        func.lower(Patient.first_name).like(word_pattern),
                        func.lower(Patient.last_name).like(word_pattern),
                        func.lower(Patient.patient_code).like(word_pattern),
                        func.lower(cast(Patient.phone, String)).like(word_pattern),
                        func.lower(cast(Patient.email, String)).like(word_pattern),
                    )
                )
            return or_(base_filter, and_(*word_filters))
            
        return base_filter

    async def search(
        self,
        q: str,
        skip: int = 0,
        limit: int = 20,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
    ) -> list[Patient]:
        query = self._base_query(nurse_id=nurse_id, allowed_patient_ids=allowed_patient_ids, hospital_id=hospital_id).where(self._search_filter(q))
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_search(
        self,
        q: str,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count()).select_from(Patient).where(Patient.is_deleted.is_(False), self._search_filter(q))
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)
        if allowed_patient_ids is not None:
            query = query.where(Patient.id.in_(allowed_patient_ids))
        if nurse_id is not None:
            from app.models.nurse_model import NursePatientAssignment
            query = query.join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id
            ).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.status == "Active"
            )
        result = await self.db.scalar(query)
        return result or 0

    async def filter_patients(
        self,
        gender: str | None = None,
        blood_group: str | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int | None = 20,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
    ) -> list[Patient]:
        query = self._base_query(nurse_id=nurse_id, allowed_patient_ids=allowed_patient_ids, hospital_id=hospital_id)
        if gender:
            query = query.where(Patient.gender == gender)
        if blood_group:
            query = query.where(Patient.blood_group == blood_group)
        if status:
            query = query.where(Patient.status == status)
        if skip:
            query = query.offset(skip)
        if limit is not None:
            query = query.limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def count_filter(
        self,
        gender: str | None = None,
        blood_group: str | None = None,
        status: str | None = None,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count()).select_from(Patient).where(Patient.is_deleted.is_(False))
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)
        if allowed_patient_ids is not None:
            query = query.where(Patient.id.in_(allowed_patient_ids))
        if nurse_id is not None:
            from app.models.nurse_model import NursePatientAssignment
            query = query.join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id
            ).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.status == "Active"
            )
        if gender:
            query = query.where(Patient.gender == gender)
        if blood_group:
            query = query.where(Patient.blood_group == blood_group)
        if status:
            query = query.where(Patient.status == status)
        return await self.db.scalar(query) or 0

    async def get_patient_stats(
        self,
        nurse_id: int | None = None,
        allowed_patient_ids: list[int] | None = None,
        hospital_id: int | None = None,
        doctor_id: int | None = None,
    ) -> dict[str, int]:
        from datetime import datetime, time
        import calendar
        from sqlalchemy import and_
        from app.utils.helpers import get_today_ist
        from app.repositories.discharge_repository import DischargeRepository
        from app.models.bed_allocation_model import Bed

        today = get_today_ist()
        start_of_today = datetime.combine(today, time.min)
        end_of_today = datetime.combine(today, time.max)
        start_of_month = datetime.combine(date(today.year, today.month, 1), time.min)
        _, last_day = calendar.monthrange(today.year, today.month)
        end_of_month = datetime.combine(date(today.year, today.month, last_day), time.max)

        # 1. Baseline patient stats + new_today + this_month
        query = select(
            func.count(case((Patient.status == "active", 1))).label("active_count"),
            func.count(case((Patient.status == "inactive", 1))).label("inactive_count"),
            func.count(
                case(
                    (
                        and_(
                            Patient.created_at >= start_of_today,
                            Patient.created_at <= end_of_today,
                        ),
                        1,
                    )
                )
            ).label("new_today"),
            func.count(
                case(
                    (
                        and_(
                            Patient.created_at >= start_of_month,
                            Patient.created_at <= end_of_month,
                        ),
                        1,
                    )
                )
            ).label("this_month"),
        ).select_from(Patient).where(Patient.is_deleted.is_(False))
        if hospital_id is not None:
            query = query.where(Patient.hospital_id == hospital_id)
        if allowed_patient_ids is not None:
            query = query.where(Patient.id.in_(allowed_patient_ids))
        if nurse_id is not None:
            from app.models.nurse_model import NursePatientAssignment
            query = query.join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id
            ).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.status == "Active"
            )
        if doctor_id is not None:
            query = query.where(
                select(Appointment.id)
                .where(
                    Appointment.patient_id == Patient.id,
                    Appointment.doctor_id == doctor_id,
                )
                .exists()
            )
        
        result = await self.db.execute(query)
        row = result.one()

        # 2. IPD: Unique active patients currently admitted/inpatient or having active IPD/Emergency appointment
        admitted_subq = (
            select(Appointment.patient_id)
            .where(
                Appointment.patient_id.isnot(None),
                or_(
                    func.lower(Appointment.admission_status) == "admitted",
                    func.lower(Appointment.appointment_type).in_(["ipd", "emergency"]),
                ),
                Appointment.appointment_status.notin_(["Cancelled", "cancelled", "CANCELLED"]),
            )
        )
        if hospital_id is not None:
            admitted_subq = admitted_subq.where(Appointment.hospital_id == hospital_id)
        if doctor_id is not None:
            admitted_subq = admitted_subq.where(Appointment.doctor_id == doctor_id)

        occupied_bed_subq = (
            select(Bed.patient_id)
            .where(
                Bed.status.in_(["Occupied", "Reserved"]),
                Bed.patient_id.isnot(None),
            )
        )
        if hospital_id is not None:
            occupied_bed_subq = occupied_bed_subq.where(Bed.hospital_id == hospital_id)

        ipd_query = (
            select(func.count(Patient.id))
            .select_from(Patient)
            .where(
                Patient.is_deleted.is_(False),
                Patient.status == "active",
                or_(
                    Patient.id.in_(admitted_subq),
                    Patient.id.in_(occupied_bed_subq),
                ),
            )
        )
        if hospital_id is not None:
            ipd_query = ipd_query.where(Patient.hospital_id == hospital_id)
        if allowed_patient_ids is not None:
            ipd_query = ipd_query.where(Patient.id.in_(allowed_patient_ids))
        if nurse_id is not None:
            from app.models.nurse_model import NursePatientAssignment
            ipd_query = ipd_query.join(
                NursePatientAssignment,
                NursePatientAssignment.patient_id == Patient.id,
            ).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.status == "Active",
            )
        if doctor_id is not None:
            ipd_query = ipd_query.where(
                select(Appointment.id)
                .where(
                    Appointment.patient_id == Patient.id,
                    Appointment.doctor_id == doctor_id,
                )
                .exists()
            )
        ipd_count = await self.db.scalar(ipd_query) or 0

        # 3. OPD: Registered active patients not currently admitted in IPD
        active_total = row.active_count or 0
        opd_count = max(0, active_total - ipd_count)

        # 4. today_discharge: Unique patients actually discharged today
        today_discharge_count = await DischargeRepository(self.db).count_today_discharged(
            on_date=today, nurse_id=nurse_id, hospital_id=hospital_id, doctor_id=doctor_id
        )

        return {
            "active_count": row.active_count or 0,
            "inactive_count": row.inactive_count or 0,
            "new_today": row.new_today or 0,
            "this_month": row.this_month or 0,
            "ipd": ipd_count,
            "opd": opd_count,
            "today_discharge": today_discharge_count,
        }

    async def create(self, patient: Patient) -> Patient:
        from app.utils.barcode_utils import assign_patient_barcode

        self.db.add(patient)
        await self.db.flush()
        await assign_patient_barcode(self.db, patient)
        await self.db.refresh(patient)
        return patient

    async def update(self, patient: Patient) -> Patient:
        await self.db.flush()
        await self.db.refresh(patient)
        return patient

    async def soft_delete(self, patient: Patient) -> Patient:
        from app.utils.helpers import utc_now

        patient.is_deleted = True
        patient.deleted_at = utc_now()
        patient.status = "inactive"
        await self.db.flush()
        return patient

    async def get_appointments(self, patient_id: int) -> list[Appointment]:
        from sqlalchemy.orm import selectinload
        result = await self.db.execute(
            select(Appointment)
            .where(Appointment.patient_id == patient_id)
            .options(selectinload(Appointment.patient))
            .order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc())
        )
        return list(result.scalars().all())

    async def add_family_member(self, member: FamilyMember) -> FamilyMember:
        self.db.add(member)
        await self.db.flush()
        await self.db.refresh(member)
        return member

    async def list_family_members(self, patient_id: int) -> list[FamilyMember]:
        result = await self.db.execute(
            select(FamilyMember).where(FamilyMember.patient_id == patient_id)
        )
        return list(result.scalars().all())

    async def add_document(self, document: PatientDocument) -> PatientDocument:
        self.db.add(document)
        await self.db.flush()
        await self.db.refresh(document)
        return document

    async def list_documents(self, patient_id: int, hospital_id: int | None = None) -> list[PatientDocument]:
        query = select(PatientDocument).where(PatientDocument.patient_id == patient_id)
        if hospital_id is not None:
            from sqlalchemy import or_, and_
            query = query.join(Patient, PatientDocument.patient_id == Patient.id).where(
                or_(
                    PatientDocument.hospital_id == hospital_id,
                    and_(PatientDocument.hospital_id.is_(None), Patient.hospital_id == hospital_id),
                )
            )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_document(self, document_id: int, hospital_id: int | None = None) -> PatientDocument | None:
        query = select(PatientDocument).where(PatientDocument.id == document_id)
        if hospital_id is not None:
            from sqlalchemy import or_, and_
            query = query.join(Patient, PatientDocument.patient_id == Patient.id).where(
                or_(
                    PatientDocument.hospital_id == hospital_id,
                    and_(PatientDocument.hospital_id.is_(None), Patient.hospital_id == hospital_id),
                )
            )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def delete_document(self, document: PatientDocument) -> None:
        await self.db.delete(document)
        await self.db.flush()

    async def get_family_member(self, member_id: int) -> FamilyMember | None:
        result = await self.db.execute(
            select(FamilyMember).where(FamilyMember.id == member_id)
        )
        return result.scalar_one_or_none()

    async def delete_family_member(self, member: FamilyMember) -> None:
        await self.db.delete(member)
        await self.db.flush()

    async def get_patient_lab_history(self, patient_id: int):
        from app.models.lab_model import TestOrder
        from app.schemas.patient_schema import LabHistoryResponse
        from datetime import datetime

        stmt = (
            select(TestOrder)
            .options(
                selectinload(TestOrder.lab_test),
                selectinload(TestOrder.samples),
                selectinload(TestOrder.reports),
            )
            .where(
                TestOrder.is_deleted.is_(False),
                or_(
                    TestOrder.patient_id == patient_id,
                    TestOrder.appointment_id.in_(
                        select(Appointment.id).where(Appointment.patient_id == patient_id)
                    ),
                ),
            )
            .order_by(TestOrder.ordered_at.desc(), TestOrder.id.desc())
        )
        result = await self.db.execute(stmt)
        orders = list(result.scalars().unique().all())

        history: list[LabHistoryResponse] = []
        for o in orders:
            # resolve sample collection date
            sample_date = None
            if hasattr(o, "samples") and o.samples:
                for s in o.samples:
                    dt = s.collected_at or s.collection_date
                    if dt:
                        sample_date = dt.strftime("%Y-%m-%d") if isinstance(dt, datetime) else str(dt)
                        break

            # resolve report availability
            has_report = False
            if hasattr(o, "reports") and o.reports:
                has_report = any(
                    (bool(r.report_path) or str(r.status or "").lower() in ["ready", "approved", "completed", "published"])
                    for r in o.reports
                )

            ord_date = (
                o.ordered_at.strftime("%Y-%m-%d")
                if isinstance(o.ordered_at, datetime)
                else str(o.ordered_at)
                if o.ordered_at
                else None
            )
            comp_date = (
                o.completed_at.strftime("%Y-%m-%d")
                if isinstance(o.completed_at, datetime)
                else str(o.completed_at)
                if o.completed_at
                else None
            )

            test_name = "Lab Test"
            category = None
            if hasattr(o, "lab_test") and o.lab_test:
                test_name = getattr(o.lab_test, "test_name", "Lab Test") or "Lab Test"
                category = getattr(o.lab_test, "category", None)

            history.append(
                LabHistoryResponse(
                    test_order_id=o.id,
                    test_name=test_name,
                    category=category,
                    status=(o.status or "ordered").upper(),
                    ordered_date=ord_date,
                    sample_collected_date=sample_date,
                    completed_date=comp_date,
                    report_available=has_report,
                )
            )

        return history
