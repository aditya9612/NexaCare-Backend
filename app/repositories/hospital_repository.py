from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.models.hospital_model import Hospital
from app.models.user_model import User
from app.models.doctor_model import Doctor
from app.models.patient_model import Patient
from app.models.appointment_model import Appointment
from app.models.billing_model import Billing
from app.models.role_model import Role
from app.core.constants import UserRole

class HospitalRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, hospital: Hospital) -> Hospital:
        self.db.add(hospital)
        await self.db.flush()
        await self.db.refresh(hospital)
        return hospital

    async def get_by_id(self, id: int) -> Hospital | None:
        result = await self.db.execute(select(Hospital).where(Hospital.id == id, Hospital.is_deleted == False))
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> Hospital | None:
        result = await self.db.execute(select(Hospital).where(Hospital.email == email))
        return result.scalar_one_or_none()

    def _build_filter_conditions(
        self,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> list:
        conditions = [Hospital.is_deleted == False]
        if is_active is not None:
            conditions.append(Hospital.is_active.is_(is_active))
        if search and search.strip():
            pattern = f"%{search.strip().lower()}%"
            conditions.append(
                or_(
                    func.lower(func.coalesce(Hospital.name, "")).like(pattern),
                    func.lower(func.coalesce(Hospital.email, "")).like(pattern),
                    func.lower(func.coalesce(Hospital.phone, "")).like(pattern),
                    func.lower(func.coalesce(Hospital.address, "")).like(pattern),
                    func.lower(func.coalesce(Hospital.website, "")).like(pattern),
                )
            )
        return conditions

    async def list_hospitals(
        self,
        skip: int = 0,
        limit: int = 100,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> list[Hospital]:
        conditions = self._build_filter_conditions(search=search, is_active=is_active)
        result = await self.db.execute(
            select(Hospital)
            .where(*conditions)
            .order_by(Hospital.id.desc())
            .offset(skip)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def count_hospitals(
        self,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> int:
        conditions = self._build_filter_conditions(search=search, is_active=is_active)
        return (
            await self.db.scalar(select(func.count()).select_from(Hospital).where(*conditions))
            or 0
        )

    async def get_hospital_counts(self) -> dict[str, int]:
        stmt = select(
            func.count(Hospital.id).label("total_hospitals"),
            func.coalesce(
                func.sum(case((Hospital.is_active.is_(True), 1), else_=0)), 0
            ).label("active_hospitals"),
            func.coalesce(
                func.sum(case((Hospital.is_active.is_(False), 1), else_=0)), 0
            ).label("inactive_hospitals"),
        ).where(Hospital.is_deleted == False)
        row = (await self.db.execute(stmt)).first()
        if not row:
            return {"total_hospitals": 0, "active_hospitals": 0, "inactive_hospitals": 0}
        return {
            "total_hospitals": int(row.total_hospitals or 0),
            "active_hospitals": int(row.active_hospitals or 0),
            "inactive_hospitals": int(row.inactive_hospitals or 0),
        }

    async def update(self, hospital: Hospital) -> Hospital:
        await self.db.flush()
        await self.db.refresh(hospital)
        return hospital

    async def delete(self, hospital: Hospital) -> None:
        hospital.is_deleted = True
        hospital.is_active = False
        await self.db.flush()

    async def get_stats(self, hospital_id: int) -> dict:
        # 1. Total Doctors
        doc_query = select(func.count(Doctor.id)).join(User, Doctor.user_id == User.id).where(
            User.hospital_id == hospital_id,
            Doctor.is_deleted == False
        )
        doctors_count = await self.db.scalar(doc_query) or 0

        # 2. Total Patients
        pat_query = select(func.count(Patient.id)).join(User, Patient.user_id == User.id).where(
            User.hospital_id == hospital_id,
            Patient.is_deleted == False
        )
        patients_count = await self.db.scalar(pat_query) or 0

        # 3. Total Appointments
        app_query = select(func.count(Appointment.id)).join(Doctor, Appointment.doctor_id == Doctor.id).join(User, Doctor.user_id == User.id).where(
            User.hospital_id == hospital_id
        )
        appointments_count = await self.db.scalar(app_query) or 0

        # 4. Total Revenue from Payments/Billing
        rev_query = select(func.sum(Billing.paid_amount)).join(Patient, Billing.patient_id == Patient.id).join(User, Patient.user_id == User.id).where(
            User.hospital_id == hospital_id
        )
        revenue_sum = await self.db.scalar(rev_query) or 0.0

        return {
            "hospital_id": hospital_id,
            "total_doctors": doctors_count,
            "total_patients": patients_count,
            "total_appointments": appointments_count,
            "revenue_summary": float(revenue_sum)
        }

    # Hospital Admin helpers
    async def create_admin_user(self, user: User) -> User:
        self.db.add(user)
        await self.db.flush()
        await self.db.refresh(user)
        return user

    def _build_admin_filter_conditions(
        self,
        search: str | None = None,
        status: str | None = None,
    ) -> list:
        conditions = [Role.name == UserRole.HOSPITAL_ADMIN]
        if status is not None:
            norm_status = str(status).strip().lower()
            if norm_status == "active":
                conditions.append(User.is_active.is_(True))
            elif norm_status == "inactive":
                conditions.append(User.is_active.is_(False))
        if search and search.strip():
            pattern = f"%{search.strip().lower()}%"
            conditions.append(
                or_(
                    func.lower(func.coalesce(User.full_name, "")).like(pattern),
                    func.lower(func.coalesce(Hospital.name, "")).like(pattern),
                )
            )
        return conditions

    async def list_admins(
        self,
        search: str | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int | None = None,
    ) -> list[User]:
        conditions = self._build_admin_filter_conditions(search=search, status=status)
        stmt = (
            select(User)
            .join(Role, User.role_id == Role.id)
            .outerjoin(Hospital, User.hospital_id == Hospital.id)
            .options(selectinload(User.hospital))
            .where(*conditions)
            .order_by(User.id.desc())
        )
        if skip:
            stmt = stmt.offset(skip)
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def count_admins(
        self,
        search: str | None = None,
        status: str | None = None,
    ) -> int:
        conditions = self._build_admin_filter_conditions(search=search, status=status)
        stmt = (
            select(func.count(User.id))
            .join(Role, User.role_id == Role.id)
            .outerjoin(Hospital, User.hospital_id == Hospital.id)
            .where(*conditions)
        )
        return int(await self.db.scalar(stmt) or 0)

    async def get_admin_counts(self) -> dict[str, int]:
        stmt = (
            select(
                func.count(User.id).label("total_admins"),
                func.coalesce(
                    func.sum(case((User.is_active.is_(True), 1), else_=0)), 0
                ).label("active_admins"),
                func.coalesce(
                    func.sum(case((User.is_active.is_(False), 1), else_=0)), 0
                ).label("inactive_admins"),
            )
            .join(Role, User.role_id == Role.id)
            .where(Role.name == UserRole.HOSPITAL_ADMIN)
        )
        row = (await self.db.execute(stmt)).first()
        if not row:
            return {"total_admins": 0, "active_admins": 0, "inactive_admins": 0}
        return {
            "total_admins": int(row.total_admins or 0),
            "active_admins": int(row.active_admins or 0),
            "inactive_admins": int(row.inactive_admins or 0),
        }

    async def get_admin_by_id(self, admin_id: int) -> User | None:
        result = await self.db.execute(
            select(User).join(Role).where(
                User.id == admin_id,
                Role.name == UserRole.HOSPITAL_ADMIN
            )
        )
        return result.scalar_one_or_none()
