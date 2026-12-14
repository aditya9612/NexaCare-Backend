from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.patient_model import Patient
from app.models.referrer_model import Referrer
from app.utils.phone_utils import indian_mobile_last10


class ReferrerRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_query(self, hospital_id: int | None = None):
        query = select(Referrer).where(Referrer.is_deleted.is_(False))
        if hospital_id is not None:
            query = query.where(Referrer.hospital_id == hospital_id)
        return query

    async def create(self, referrer: Referrer) -> Referrer:
        self.db.add(referrer)
        await self.db.flush()
        return referrer

    async def update(self, referrer: Referrer) -> Referrer:
        await self.db.flush()
        return referrer

    async def get_by_id(self, referrer_id: int, hospital_id: int | None = None) -> Referrer | None:
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(Referrer.id == referrer_id)
        )
        return result.scalar_one_or_none()

    async def get_by_phone_key(self, hospital_id: int, phone_key: str) -> Referrer | None:
        if not phone_key:
            return None
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(Referrer.phone_key == phone_key)
        )
        return result.scalars().first()

    async def get_by_internal_doctor(
        self, hospital_id: int, internal_doctor_id: int
    ) -> Referrer | None:
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(
                Referrer.internal_doctor_id == internal_doctor_id
            )
        )
        return result.scalars().first()

    async def get_by_name_and_type(
        self, hospital_id: int, name: str, referrer_type: str
    ) -> Referrer | None:
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(
                func.lower(Referrer.name) == name.strip().lower(),
                func.upper(Referrer.type) == referrer_type.strip().upper(),
            )
        )
        return result.scalars().first()

    async def find_existing(
        self,
        hospital_id: int,
        phone: str | None = None,
        internal_doctor_id: int | None = None,
        name: str | None = None,
        referrer_type: str | None = None,
    ) -> Referrer | None:
        if internal_doctor_id:
            found = await self.get_by_internal_doctor(hospital_id, internal_doctor_id)
            if found:
                return found
        phone_key = indian_mobile_last10(phone) if phone else ""
        if phone_key:
            found = await self.get_by_phone_key(hospital_id, phone_key)
            if found:
                return found
        if name and referrer_type:
            return await self.get_by_name_and_type(hospital_id, name, referrer_type)
        return None

    async def list_all(
        self,
        skip: int = 0,
        limit: int | None = 20,
        search: str | None = None,
        referrer_type: str | None = None,
        hospital_id: int | None = None,
    ) -> list[Referrer]:
        stmt = self._base_query(hospital_id=hospital_id)
        if referrer_type:
            stmt = stmt.where(func.upper(Referrer.type) == referrer_type.strip().upper())
        if search and search.strip():
            q = f"%{search.strip().lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(Referrer.name).like(q),
                    Referrer.phone.like(f"%{search.strip()}%"),
                    Referrer.phone_key.like(f"%{search.strip()}%"),
                )
            )
        stmt = stmt.order_by(Referrer.name.asc())
        if skip:
            stmt = stmt.offset(skip)
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await self.db.execute(stmt.options(selectinload(Referrer.internal_doctor)))
        return list(result.scalars().all())

    async def count_all(
        self,
        search: str | None = None,
        referrer_type: str | None = None,
        hospital_id: int | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Referrer).where(Referrer.is_deleted.is_(False))
        if hospital_id is not None:
            stmt = stmt.where(Referrer.hospital_id == hospital_id)
        if referrer_type:
            stmt = stmt.where(func.upper(Referrer.type) == referrer_type.strip().upper())
        if search and search.strip():
            q = f"%{search.strip().lower()}%"
            stmt = stmt.where(
                or_(
                    func.lower(Referrer.name).like(q),
                    Referrer.phone.like(f"%{search.strip()}%"),
                    Referrer.phone_key.like(f"%{search.strip()}%"),
                )
            )
        return await self.db.scalar(stmt) or 0

    async def patient_counts(self, referrer_ids: list[int], hospital_id: int | None = None) -> dict[int, int]:
        if not referrer_ids:
            return {}
        stmt = (
            select(Patient.referred_by_id, func.count(Patient.id))
            .where(
                Patient.is_deleted.is_(False),
                Patient.referred_by_id.in_(referrer_ids),
            )
            .group_by(Patient.referred_by_id)
        )
        if hospital_id is not None:
            stmt = stmt.where(Patient.hospital_id == hospital_id)
        rows = (await self.db.execute(stmt)).all()
        return {int(rid): int(cnt) for rid, cnt in rows if rid is not None}
