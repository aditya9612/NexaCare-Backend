from datetime import date, datetime

from sqlalchemy import and_, false, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.constants import AppointmentStatus
from app.models.appointment_model import Appointment


class AppointmentRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_all(
        self,
        skip: int = 0,
        limit: int = 20,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        status: str | None = None,
        appointment_date: date | None = None,
        appointment_type: str | None = None,
        booking_source: str | None = None,
        sort_by: str = "appointment_date",
        sort_order: str = "desc",
        start_date: date | None = None,
        end_date: date | None = None,
        admission_status: str | None = None,
        triage_level: int | None = None,
        disposition: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
        exclude_active_discharges: bool = False,
    ) -> list[Appointment]:
        query = select(Appointment).options(joinedload(Appointment.patient))
        query = self._apply_filters(
            query=query,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            status=status,
            appointment_date=appointment_date,
            start_date=start_date,
            end_date=end_date,
            appointment_type=appointment_type,
            booking_source=booking_source,
            admission_status=admission_status,
            triage_level=triage_level,
            disposition=disposition,
            search=search,
            hospital_id=hospital_id,
        )
        column = getattr(Appointment, sort_by, Appointment.appointment_date)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().unique().all())

    async def count_all(
        self,
        patient_id: int | None = None,
        doctor_id: int | list[int] | tuple[int, ...] | set[int] | None = None,
        department_id: int | None = None,
        status: str | None = None,
        appointment_date: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        appointment_type: str | None = None,
        booking_source: str | None = None,
        admission_status: str | None = None,
        triage_level: int | None = None,
        disposition: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
        exclude_active_discharges: bool = False,
    ) -> int:
        if isinstance(doctor_id, (list, tuple, set)) and not doctor_id:
            return 0
        query = select(func.count(func.distinct(Appointment.id))).select_from(Appointment)
        query = self._apply_filters(
            query=query,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            status=status,
            appointment_date=appointment_date,
            start_date=start_date,
            end_date=end_date,
            appointment_type=appointment_type,
            booking_source=booking_source,
            admission_status=admission_status,
            triage_level=triage_level,
            disposition=disposition,
            search=search,
            hospital_id=hospital_id,
            exclude_active_discharges=exclude_active_discharges,
        )
        return await self.db.scalar(query) or 0

    async def count_ipd(
        self,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        appointment_date: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count(func.distinct(Appointment.id))).select_from(Appointment)
        query = self._apply_filters(
            query=query,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            appointment_date=appointment_date,
            start_date=start_date,
            end_date=end_date,
            hospital_id=hospital_id,
        )
        is_ipd_cond = or_(
            func.coalesce(func.lower(Appointment.appointment_type), "").in_(["ipd", "emergency"]),
            func.coalesce(func.lower(Appointment.admission_status), "").in_(["admitted", "admit-recommended", "admit recommended", "admit_recommended"]),
            func.coalesce(Appointment.admission_recommended, False).is_(True),
        )
        query = query.where(is_ipd_cond)
        return await self.db.scalar(query) or 0

    async def count_opd(
        self,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        appointment_date: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count(func.distinct(Appointment.id))).select_from(Appointment)
        query = self._apply_filters(
            query=query,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            appointment_date=appointment_date,
            start_date=start_date,
            end_date=end_date,
            hospital_id=hospital_id,
        )
        is_ipd_cond = or_(
            func.coalesce(func.lower(Appointment.appointment_type), "").in_(["ipd", "emergency"]),
            func.coalesce(func.lower(Appointment.admission_status), "").in_(["admitted", "admit-recommended", "admit recommended", "admit_recommended"]),
            func.coalesce(Appointment.admission_recommended, False).is_(True),
        )
        query = query.where(not_(is_ipd_cond))
        return await self.db.scalar(query) or 0

    @staticmethod
    def _apply_search_filter(query, search: str | None):
        if not search or not str(search).strip():
            return query
        from app.models.doctor_model import Doctor
        from app.models.patient_model import Patient

        terms = [t.lower() for t in str(search).strip().split() if t]
        if not terms:
            return query

        full_pattern = f"%{' '.join(terms)}%"
        patient_full_name = func.lower(
            func.trim(func.concat(func.coalesce(Patient.first_name, ""), " ", func.coalesce(Patient.last_name, "")))
        )
        patient_rev_name = func.lower(
            func.trim(func.concat(func.coalesce(Patient.last_name, ""), " ", func.coalesce(Patient.first_name, "")))
        )
        doctor_full_name = func.lower(
            func.trim(func.concat(func.coalesce(Doctor.first_name, ""), " ", func.coalesce(Doctor.last_name, "")))
        )
        doctor_rev_name = func.lower(
            func.trim(func.concat(func.coalesce(Doctor.last_name, ""), " ", func.coalesce(Doctor.first_name, "")))
        )

        search_clauses = [
            func.lower(func.coalesce(Appointment.appointment_number, "")).like(full_pattern),
            func.lower(func.coalesce(Appointment.queue_token, "")).like(full_pattern),
            func.lower(func.coalesce(Patient.patient_code, "")).like(full_pattern),
            func.lower(func.coalesce(Patient.phone, "")).like(full_pattern),
            patient_full_name.like(full_pattern),
            patient_rev_name.like(full_pattern),
            doctor_full_name.like(full_pattern),
            doctor_rev_name.like(full_pattern),
        ]

        if len(terms) > 1:
            search_clauses.append(
                and_(
                    *[
                        or_(
                            func.lower(func.coalesce(Patient.first_name, "")).like(f"%{t}%"),
                            func.lower(func.coalesce(Patient.last_name, "")).like(f"%{t}%"),
                        )
                        for t in terms
                    ]
                )
            )
            doctor_terms = [t for t in terms if t not in ("dr", "dr.")]
            if doctor_terms:
                search_clauses.append(
                    and_(
                        *[
                            or_(
                                func.lower(func.coalesce(Doctor.first_name, "")).like(f"%{t}%"),
                                func.lower(func.coalesce(Doctor.last_name, "")).like(f"%{t}%"),
                            )
                            for t in doctor_terms
                        ]
                    )
                )

        return (
            query.outerjoin(Patient, Appointment.patient_id == Patient.id)
            .outerjoin(Doctor, Appointment.doctor_id == Doctor.id)
            .where(or_(*search_clauses))
        )

    def _apply_filters(
        self,
        query,
        patient_id=None,
        doctor_id=None,
        department_id=None,
        status=None,
        appointment_date=None,
        start_date: date | None = None,
        end_date: date | None = None,
        appointment_type=None,
        booking_source=None,
        admission_status=None,
        triage_level=None,
        disposition=None,
        search: str | None = None,
        hospital_id: int | None = None,
        exclude_active_discharges: bool = False,
    ):
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        if patient_id:
            if isinstance(patient_id, (list, tuple, set)):
                query = query.where(Appointment.patient_id.in_(patient_id))
            else:
                query = query.where(Appointment.patient_id == patient_id)
        if doctor_id is not None:
            if isinstance(doctor_id, (list, tuple, set)):
                doctor_ids = list(doctor_id)
                query = query.where(Appointment.doctor_id.in_(doctor_ids) if doctor_ids else false())
            elif doctor_id:
                query = query.where(Appointment.doctor_id == doctor_id)
        if department_id:
            query = query.where(Appointment.department_id == department_id)
        if status:
            if isinstance(status, (list, tuple, set)):
                query = query.where(Appointment.appointment_status.in_(status))
            else:
                s_lower = str(status).strip().lower().replace("_", "-")
                if s_lower in ("check-in", "checked-in"):
                    query = query.where(
                        Appointment.appointment_status.in_(["Checked-In", "Check-in", "checked-in", "checked_in", "Check-In"])
                    )
                elif s_lower in ("check-out", "checked-out"):
                    query = query.where(
                        Appointment.appointment_status.in_(["Checked-Out", "Checked-out", "checked-out", "Check-out", "Check-Out"])
                    )
                elif s_lower in ("in-progress", "in-consultation", "in_consultation"):
                    query = query.where(
                        or_(
                            Appointment.appointment_status.in_(["In-Progress", "in-progress", "In-progress", "in_progress", "In_Progress"]),
                            Appointment.queue_status.in_(["IN_CONSULTATION", "in_consultation", "IN-PROGRESS", "in-progress"]),
                        )
                    )
                elif s_lower == "waiting":
                    query = query.where(func.upper(Appointment.queue_status) == "WAITING")
                elif s_lower == "pending":
                    query = query.where(Appointment.appointment_status.in_(["Pending", "pending", "PENDING"]))
                elif s_lower == "confirmed":
                    query = query.where(Appointment.appointment_status.in_(["Confirmed", "confirmed", "CONFIRMED"]))
                elif s_lower == "completed":
                    query = query.where(Appointment.appointment_status.in_(["Completed", "completed", "COMPLETED"]))
                elif s_lower in ("cancelled", "canceled"):
                    query = query.where(Appointment.appointment_status.in_(["Cancelled", "cancelled", "CANCELLED", "Canceled", "canceled"]))
                elif s_lower in ("no-show", "no show"):
                    query = query.where(Appointment.appointment_status.in_(["No Show", "no show", "NO SHOW", "No-Show", "no-show"]))
                elif s_lower in ("admit-recommended", "admit recommended", "admit_recommended"):
                    query = query.where(
                        or_(
                            Appointment.admission_status.in_(["Admit Recommended", "admit recommended", "Admit-Recommended", "admit-recommended", "admit_recommended"]),
                            Appointment.appointment_status.in_(["Admit Recommended", "admit recommended", "Admit-Recommended", "admit-recommended", "admit_recommended"]),
                        )
                    )
                elif s_lower in ("admitted", "admit"):
                    query = query.where(
                        or_(
                            Appointment.admission_status.in_(["Admitted", "admitted", "ADMITTED"]),
                            Appointment.appointment_status.in_(["Admitted", "admitted", "ADMITTED"]),
                        )
                    )
                else:
                    query = query.where(func.lower(Appointment.appointment_status) == func.lower(status))
        if admission_status:
            if isinstance(admission_status, (list, tuple, set)):
                query = query.where(Appointment.admission_status.in_(admission_status))
            else:
                adm_lower = str(admission_status).strip().lower().replace("_", "-")
                if adm_lower in ("admit-recommended", "admit recommended", "admit_recommended"):
                    query = query.where(
                        or_(
                            Appointment.admission_status.in_(["Admit Recommended", "admit recommended", "Admit-Recommended", "admit-recommended", "admit_recommended"]),
                            func.lower(Appointment.admission_status).in_(["admit recommended", "admit-recommended", "admit_recommended"]),
                        )
                    )
                elif adm_lower in ("admitted", "admit"):
                    query = query.where(
                        Appointment.admission_status.in_(["Admitted", "admitted", "ADMITTED"])
                    )
                else:
                    query = query.where(func.lower(Appointment.admission_status) == func.lower(admission_status))
        if appointment_date:
            query = query.where(Appointment.appointment_date == appointment_date)
        if start_date:
            query = query.where(Appointment.appointment_date >= start_date)
        if end_date:
            query = query.where(Appointment.appointment_date <= end_date)
        if appointment_type:
            if isinstance(appointment_type, (list, tuple, set)):
                query = query.where(
                    func.lower(Appointment.appointment_type).in_([str(t).strip().lower() for t in appointment_type])
                )
            else:
                query = query.where(
                    func.lower(Appointment.appointment_type) == func.lower(str(appointment_type).strip())
                )
        if booking_source:
            query = query.where(
                func.lower(Appointment.booking_source) == func.lower(str(booking_source).strip())
            )
        if triage_level is not None:
            query = query.where(Appointment.triage_level == triage_level)
        if disposition:
            query = query.where(func.lower(Appointment.disposition) == func.lower(str(disposition).strip()))
        if search and str(search).strip():
            query = self._apply_search_filter(query, search)
        if exclude_active_discharges:
            from app.models.discharge_model import Discharge
            active_discharge_subquery = (
                select(1)
                .where(
                    Discharge.appointment_id == Appointment.id,
                    Discharge.hospital_id == Appointment.hospital_id,
                    Discharge.discharge_status.in_(["PENDING_CLEARANCES", "CLEARED"]),
                )
                .exists()
            )
            query = query.where(~active_discharge_subquery)
        return query

    async def get_by_id(self, appointment_id: int, hospital_id: int | None = None) -> Appointment | None:
        query = (
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(Appointment.id == appointment_id)
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def exists_conflict(
        self,
        doctor_id: int,
        appointment_date: date,
        appointment_time,
        exclude_id: int | None = None,
    ) -> bool:
        query = select(Appointment).where(
            Appointment.doctor_id == doctor_id,
            Appointment.appointment_date == appointment_date,
            Appointment.appointment_time == appointment_time,
            Appointment.appointment_status.in_(list(AppointmentStatus.ACTIVE)),
        )
        if exclude_id:
            query = query.where(Appointment.id != exclude_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none() is not None

    async def get_next_token(self, doctor_id: int | None, appointment_date: date, hospital_id: int | None = None) -> int:
        query = select(func.max(Appointment.token_number)).where(
            Appointment.appointment_date == appointment_date,
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        result = await self.db.scalar(query)
        return (result or 0) + 1

    async def get_next_queue_token(self, appointment_date: date, hospital_id: int | None = None) -> str:
        query = select(Appointment.queue_token).where(
            Appointment.appointment_date == appointment_date,
            Appointment.queue_token.isnot(None)
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        result = await self.db.execute(query)
        tokens = []
        if hasattr(result, "scalars"):
            sc = result.scalars()
            if hasattr(sc, "all") and not hasattr(sc.all, "__await__"):
                tokens = list(sc.all())
            elif hasattr(sc, "__iter__"):
                tokens = list(sc)
        
        max_num = 0
        for t in tokens:
            if isinstance(t, str) and t.startswith("T-"):
                try:
                    num = int(t[2:])
                    if num > max_num:
                        max_num = num
                except ValueError:
                    pass
        return f"T-{max_num + 1}"

    async def create(self, appointment: Appointment) -> Appointment:
        self.db.add(appointment)
        await self.db.flush()
        await self.db.refresh(appointment)
        result = await self.db.execute(
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(Appointment.id == appointment.id)
        )
        return result.scalar_one()

    async def update(self, appointment: Appointment) -> Appointment:
        await self.db.flush()
        await self.db.refresh(appointment)
        result = await self.db.execute(
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(Appointment.id == appointment.id)
        )
        return result.scalar_one()

    async def delete(self, appointment: Appointment) -> None:
        await self.db.delete(appointment)
        await self.db.flush()

    async def get_calendar(
        self,
        start_date: date,
        end_date: date,
        doctor_id: int | None = None,
        patient_id: int | list[int] | set[int] | tuple[int, ...] | None = None,
        hospital_id: int | None = None,
    ) -> list[Appointment]:
        if patient_id is not None and isinstance(patient_id, (list, tuple, set)) and len(patient_id) == 0:
            return []
        query = (
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(
                Appointment.appointment_date >= start_date,
                Appointment.appointment_date <= end_date,
            )
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        if doctor_id is not None:
            query = query.where(Appointment.doctor_id == doctor_id)
        if patient_id is not None:
            if isinstance(patient_id, (list, tuple, set)):
                query = query.where(Appointment.patient_id.in_(list(patient_id)))
            else:
                query = query.where(Appointment.patient_id == patient_id)
        query = query.order_by(Appointment.appointment_date, Appointment.appointment_time)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_today(
        self,
        on_date: date | None = None,
        hospital_id: int | None = None,
        patient_id: int | list[int] | set[int] | tuple[int, ...] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        status: str | None = None,
        admission_status: str | None = None,
    ) -> list[Appointment]:
        if on_date is None:
            from app.utils.helpers import get_today_ist
            on_date = get_today_ist()
        if patient_id is not None and isinstance(patient_id, (list, tuple, set)) and len(patient_id) == 0:
            return []
        query = (
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(Appointment.appointment_date == on_date)
        )
        query = self._apply_filters(
            query=query,
            hospital_id=hospital_id,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            status=status,
            admission_status=admission_status,
        )
        query = query.order_by(Appointment.appointment_time)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_upcoming(
        self,
        limit: int = 20,
        hospital_id: int | None = None,
        patient_id: int | list[int] | set[int] | tuple[int, ...] | None = None,
        doctor_id: int | None = None,
    ) -> list[Appointment]:
        if patient_id is not None and isinstance(patient_id, (list, tuple, set)) and len(patient_id) == 0:
            return []

        from app.utils.helpers import get_today_ist
        today = get_today_ist()
        query = (
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(
                Appointment.appointment_date >= today,
                Appointment.appointment_status.in_(list(AppointmentStatus.ACTIVE)),
            )
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        if doctor_id is not None:
            query = query.where(Appointment.doctor_id == doctor_id)
        if patient_id is not None:
            if isinstance(patient_id, (list, tuple, set)):
                query = query.where(Appointment.patient_id.in_(list(patient_id)))
            else:
                query = query.where(Appointment.patient_id == patient_id)
        query = query.order_by(Appointment.appointment_date, Appointment.appointment_time).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def count_by_status(self, status: str, on_date: date | None = None, hospital_id: int | None = None) -> int:
        query = select(func.count()).select_from(Appointment).where(Appointment.appointment_status == status)
        if on_date:
            query = query.where(Appointment.appointment_date == on_date)
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        return await self.db.scalar(query) or 0

    async def count_today(self, hospital_id: int | None = None) -> int:
        query = select(func.count()).select_from(Appointment).where(Appointment.appointment_date == date.today())
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        return (
            await self.db.scalar(query)
            or 0
        )

    async def list_needing_voice_reminder(self, target_date: date, hospital_id: int | None = None) -> list[Appointment]:
        query = select(Appointment).where(
            Appointment.appointment_date == target_date,
            Appointment.reminder_sent.is_(False),
            Appointment.appointment_status.in_(list(AppointmentStatus.ACTIVE)),
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_upcoming_appointments(
        self,
        doctor_id: int | list[int] | tuple[int, ...] | set[int],
        limit: int = 10,
        hospital_id: int | None = None,
    ) -> list[Appointment]:
        from app.utils.helpers import get_today_ist
        from sqlalchemy.orm import joinedload

        if isinstance(doctor_id, (list, tuple, set)):
            doctor_ids = list(doctor_id)
            if not doctor_ids:
                return []
            doctor_filter = Appointment.doctor_id.in_(doctor_ids)
        else:
            doctor_filter = Appointment.doctor_id == doctor_id

        current_date = get_today_ist()
        
        excluded_statuses = [
            AppointmentStatus.CANCELLED,
            AppointmentStatus.COMPLETED,
            "Cancelled",
            "Completed",
            "Checked-Out",
            "checked-out",
            "No Show",
            "no-show",
        ]
        from datetime import timezone, timedelta
        now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).replace(tzinfo=None)
        current_date = now_ist.date()
        current_time = now_ist.time()
        query = (
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(
                doctor_filter,
                Appointment.appointment_date >= current_date,
                Appointment.appointment_status.notin_(excluded_statuses),
                Appointment.appointment_status.in_(list(AppointmentStatus.ACTIVE)),
                or_(
                    Appointment.appointment_date > current_date,
                    and_(
                        Appointment.appointment_date == current_date,
                        Appointment.appointment_time >= current_time,
                    ),
                ),
            )
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        query = query.order_by(Appointment.appointment_date.asc(), Appointment.appointment_time.asc()).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_confirmed_appointments(
        self,
        skip: int = 0,
        limit: int = 20,
        search: str | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        appointment_date: date | None = None,
        hospital_id: int | None = None,
    ) -> list[Appointment]:
        from app.models.patient_model import Patient
        from sqlalchemy.orm import joinedload
        
        query = select(Appointment).where(
            Appointment.appointment_status == AppointmentStatus.CONFIRMED
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        
        if search and str(search).strip():
            query = self._apply_search_filter(query, search)
            
        if doctor_id:
            query = query.where(Appointment.doctor_id == doctor_id)
        if department_id:
            query = query.where(Appointment.department_id == department_id)
        if appointment_date:
            query = query.where(Appointment.appointment_date == appointment_date)
            
        query = query.options(
            joinedload(Appointment.patient),
            joinedload(Appointment.doctor),
            joinedload(Appointment.department)
        ).order_by(
            Appointment.appointment_date.asc(),
            Appointment.appointment_time.asc()
        )
        
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().unique().all())

    async def count_confirmed_appointments(
        self,
        search: str | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        appointment_date: date | None = None,
        hospital_id: int | None = None,
    ) -> int:
        from app.models.patient_model import Patient
        
        query = select(func.count(func.distinct(Appointment.id))).select_from(Appointment).where(
            Appointment.appointment_status == AppointmentStatus.CONFIRMED
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        
        if search and str(search).strip():
            query = self._apply_search_filter(query, search)
            
        if doctor_id:
            query = query.where(Appointment.doctor_id == doctor_id)
        if department_id:
            query = query.where(Appointment.department_id == department_id)
        if appointment_date:
            query = query.where(Appointment.appointment_date == appointment_date)
            
        return await self.db.scalar(query) or 0

    async def list_for_export(
        self,
        patient_id: int | list[int] | set[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        status: str | None = None,
        appointment_date: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        appointment_type: str | None = None,
        booking_source: str | None = None,
        admission_status: str | None = None,
        triage_level: int | None = None,
        disposition: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
        limit: int = 10000,
    ) -> list[Appointment]:
        from app.models.department_model import Department
        from app.models.doctor_model import Doctor
        from app.models.patient_model import Patient

        query = (
            select(Appointment)
            .options(
                joinedload(Appointment.patient),
                joinedload(Appointment.doctor),
                joinedload(Appointment.department),
            )
        )
        query = self._apply_filters(
            query=query,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            status=status,
            appointment_date=appointment_date,
            start_date=start_date,
            end_date=end_date,
            appointment_type=appointment_type,
            booking_source=booking_source,
            admission_status=admission_status,
            triage_level=triage_level,
            disposition=disposition,
            search=search,
            hospital_id=hospital_id,
        )
        query = query.order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc()).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().unique().all())

