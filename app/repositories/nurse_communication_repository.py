from datetime import datetime

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload

from app.models.nurse_model import Nurse, PatientUpdate, EmergencyAlert
from app.models.patient_model import Patient
from app.models.user_model import User


class NurseCommunicationRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_patient_update(self, patient_update: PatientUpdate) -> PatientUpdate:
        self.db.add(patient_update)
        await self.db.flush()
        return patient_update

    async def get_patient_update(self, update_id: int) -> PatientUpdate | None:
        result = await self.db.execute(
            select(PatientUpdate)
            .options(joinedload(PatientUpdate.nurse).joinedload(Nurse.user))
            .where(PatientUpdate.id == update_id)
        )
        return result.scalar_one_or_none()

    async def update_patient_update(self, patient_update: PatientUpdate) -> PatientUpdate:
        await self.db.flush()
        await self.db.refresh(patient_update)
        return patient_update

    async def get_patient_updates(self, patient_id: int) -> list[PatientUpdate]:
        result = await self.db.execute(
            select(PatientUpdate)
            .options(joinedload(PatientUpdate.nurse).joinedload(Nurse.user))
            .where(PatientUpdate.patient_id == patient_id)
            .order_by(PatientUpdate.created_at.desc())
        )
        return list(result.scalars().all())

    async def list_patient_updates(
        self,
        nurse_id: int | None = None,
        patient_id: int | None = None,
        severity: str | None = None,
    ) -> list[PatientUpdate]:
        query = (
            select(PatientUpdate)
            .options(joinedload(PatientUpdate.nurse).joinedload(Nurse.user))
        )
        if patient_id is not None:
            query = query.where(PatientUpdate.patient_id == patient_id)
        if nurse_id is not None:
            query = query.where(PatientUpdate.nurse_id == nurse_id)
        if severity is not None:
            query = query.where(func.upper(PatientUpdate.severity) == severity.upper())
        query = query.order_by(PatientUpdate.created_at.desc())
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def create_emergency_alert(self, emergency_alert: EmergencyAlert) -> EmergencyAlert:
        self.db.add(emergency_alert)
        await self.db.flush()
        return emergency_alert

    async def get_emergency_alerts_by_nurse(self, nurse_id: int) -> list[EmergencyAlert]:
        result = await self.db.execute(
            select(EmergencyAlert)
            .where(EmergencyAlert.nurse_id == nurse_id)
            .order_by(EmergencyAlert.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_emergency_alert_by_id(self, alert_id: int, nurse_id: int) -> EmergencyAlert | None:
        result = await self.db.execute(
            select(EmergencyAlert).where(
                EmergencyAlert.id == alert_id,
                EmergencyAlert.nurse_id == nurse_id,
            )
        )
        return result.scalar_one_or_none()

    async def update_emergency_alert(self, emergency_alert: EmergencyAlert) -> EmergencyAlert:
        await self.db.flush()
        await self.db.refresh(emergency_alert)
        return emergency_alert

    async def get_emergency_alert(self, alert_id: int) -> EmergencyAlert | None:
        result = await self.db.execute(
            select(EmergencyAlert).where(EmergencyAlert.id == alert_id)
        )
        return result.scalar_one_or_none()

    async def delete_emergency_alert(self, emergency_alert: EmergencyAlert) -> None:
        await self.db.delete(emergency_alert)
        await self.db.flush()

    def _build_alert_filter_query(
        self,
        base_query,
        *,
        hospital_id: int | None = None,
        nurse_id: int | None = None,
        search: str | None = None,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
    ):
        nurse_user = aliased(User)
        query = (
            base_query.outerjoin(Patient, EmergencyAlert.patient_id == Patient.id)
            .outerjoin(Nurse, EmergencyAlert.nurse_id == Nurse.id)
            .outerjoin(nurse_user, Nurse.user_id == nurse_user.id)
        )
        if hospital_id is not None:
            query = query.where(
                Patient.hospital_id == hospital_id,
                Nurse.hospital_id == hospital_id,
            )
        if nurse_id is not None:
            query = query.where(EmergencyAlert.nurse_id == nurse_id)
        if start_dt is not None:
            query = query.where(EmergencyAlert.created_at >= start_dt)
        if end_dt is not None:
            query = query.where(EmergencyAlert.created_at <= end_dt)
        if search and search.strip():
            term = search.strip()
            pattern = f"%{term}%"
            search_clauses = [
                Patient.first_name.ilike(pattern),
                Patient.last_name.ilike(pattern),
                func.concat(
                    func.coalesce(Patient.first_name, ""),
                    " ",
                    func.coalesce(Patient.last_name, ""),
                ).ilike(pattern),
                Patient.patient_code.ilike(pattern),
                nurse_user.full_name.ilike(pattern),
            ]
            if term.isdigit():
                numeric_id = int(term)
                search_clauses.append(EmergencyAlert.id == numeric_id)
                search_clauses.append(EmergencyAlert.patient_id == numeric_id)
            query = query.where(or_(*search_clauses))
        return query

    async def list_emergency_alerts(
        self,
        *,
        hospital_id: int | None = None,
        nurse_id: int | None = None,
        search: str | None = None,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
        sort_by: str = "pending",
        sort_order: str = "desc",
    ) -> list[EmergencyAlert]:
        from app.models.appointment_model import Appointment
        from app.models.doctor_model import Doctor

        query = select(EmergencyAlert).options(
            joinedload(EmergencyAlert.patient),
            joinedload(EmergencyAlert.nurse).joinedload(Nurse.user),
            joinedload(EmergencyAlert.appointment).joinedload(Appointment.doctor),
        )
        query = self._build_alert_filter_query(
            query,
            hospital_id=hospital_id,
            nurse_id=nurse_id,
            search=search,
            start_dt=start_dt,
            end_dt=end_dt,
        )

        is_asc = (sort_order or "desc").strip().lower() == "asc"
        sort_key = (sort_by or "pending").strip().lower()
        created_expr = (
            EmergencyAlert.created_at.asc() if is_asc else EmergencyAlert.created_at.desc()
        )
        id_expr = EmergencyAlert.id.asc() if is_asc else EmergencyAlert.id.desc()

        if sort_key in ("pending", "pending_first"):
            pending_rank = case(
                (func.lower(func.coalesce(EmergencyAlert.status, "pending")) == "pending", 0),
                else_=1,
            ).asc()
            query = query.order_by(pending_rank, created_expr, id_expr)
        elif sort_key == "created_at":
            query = query.order_by(created_expr, id_expr)
        elif sort_key == "acknowledged_at":
            ack_expr = (
                EmergencyAlert.acknowledged_at.asc()
                if is_asc
                else EmergencyAlert.acknowledged_at.desc()
            )
            query = query.order_by(ack_expr, created_expr, id_expr)
        elif sort_key == "status":
            st_expr = (
                EmergencyAlert.status.asc() if is_asc else EmergencyAlert.status.desc()
            )
            query = query.order_by(st_expr, created_expr, id_expr)
        else:
            pending_rank = case(
                (func.lower(func.coalesce(EmergencyAlert.status, "pending")) == "pending", 0),
                else_=1,
            ).asc()
            query = query.order_by(pending_rank, created_expr, id_expr)

        result = await self.db.execute(query)
        return list(result.scalars().unique().all())

    async def get_emergency_alert_counts(
        self,
        *,
        hospital_id: int | None = None,
        nurse_id: int | None = None,
        search: str | None = None,
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
    ) -> dict[str, int]:
        status_lower = func.lower(func.coalesce(EmergencyAlert.status, "pending"))
        query = select(
            func.count(EmergencyAlert.id).label("total_alerts"),
            func.coalesce(
                func.sum(case((status_lower == "acknowledged", 1), else_=0)),
                0,
            ).label("acknowledged_alerts"),
            func.coalesce(
                func.sum(case((status_lower == "pending", 1), else_=0)),
                0,
            ).label("pending_alerts"),
        ).select_from(EmergencyAlert)

        query = self._build_alert_filter_query(
            query,
            hospital_id=hospital_id,
            nurse_id=nurse_id,
            search=search,
            start_dt=start_dt,
            end_dt=end_dt,
        )

        res = await self.db.execute(query)
        row = res.one()
        if hasattr(row, "_mapping"):
            m = row._mapping
            return {
                "total_alerts": int(m.get("total_alerts", 0) or 0),
                "acknowledged_alerts": int(m.get("acknowledged_alerts", 0) or 0),
                "pending_alerts": int(m.get("pending_alerts", 0) or 0),
            }
        return {
            "total_alerts": int(getattr(row, "total_alerts", 0) or 0),
            "acknowledged_alerts": int(getattr(row, "acknowledged_alerts", 0) or 0),
            "pending_alerts": int(getattr(row, "pending_alerts", 0) or 0),
        }
