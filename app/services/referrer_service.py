from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import ReferrerType
from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
from app.core.exceptions import BadRequestException, NotFoundException
from app.models.referrer_model import Referrer
from app.repositories.doctor_repository import DoctorRepository
from app.repositories.referrer_repository import ReferrerRepository
from app.schemas.referrer_schema import (
    ReferrerCreate,
    ReferrerInlineCreate,
    ReferrerResponse,
    ReferrerUpdate,
)
from app.utils.pagination import PaginatedResult, build_paginated_result
from app.utils.phone_utils import indian_mobile_last10


class ReferrerService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = ReferrerRepository(db)

    def _to_response(self, referrer: Referrer, patient_count: int = 0) -> ReferrerResponse:
        res = ReferrerResponse.model_validate(referrer)
        res.patient_count = patient_count
        return res

    def _hospital_id(self, current_user, hospital_id: int | None = None) -> int:
        target = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target is None:
            raise BadRequestException("Target hospital tenant must be specified.")
        return target

    async def _validate_internal_doctor(self, hospital_id: int, doctor_id: int | None) -> None:
        if doctor_id is None:
            return
        doctor = await DoctorRepository(self.db).get_by_id(doctor_id, hospital_id=hospital_id)
        if not doctor:
            raise NotFoundException("Doctor not found")

    def _phone_key(self, phone: str | None) -> str | None:
        key = indian_mobile_last10(phone) if phone else ""
        return key or None

    async def find_or_create(
        self,
        hospital_id: int,
        data: ReferrerInlineCreate,
    ) -> Referrer:
        await self._validate_internal_doctor(hospital_id, data.internal_doctor_id)
        referrer_type = data.type or ReferrerType.OTHER
        existing = await self.repo.find_existing(
            hospital_id=hospital_id,
            phone=data.phone,
            internal_doctor_id=data.internal_doctor_id,
            name=data.name,
            referrer_type=referrer_type,
        )
        if existing:
            changed = False
            if data.phone and not existing.phone:
                existing.phone = data.phone
                existing.phone_key = self._phone_key(data.phone)
                changed = True
            if data.internal_doctor_id and not existing.internal_doctor_id:
                existing.internal_doctor_id = data.internal_doctor_id
                changed = True
            if data.notes and not existing.notes:
                existing.notes = data.notes
                changed = True
            if changed:
                await self.repo.update(existing)
            return existing

        if data.internal_doctor_id:
            doctor = await DoctorRepository(self.db).get_by_id(
                data.internal_doctor_id, hospital_id=hospital_id
            )
            name = data.name or f"{doctor.first_name} {doctor.last_name}".strip()
        else:
            name = data.name

        referrer = Referrer(
            hospital_id=hospital_id,
            name=name,
            phone=data.phone,
            phone_key=self._phone_key(data.phone),
            type=referrer_type,
            internal_doctor_id=data.internal_doctor_id,
            notes=data.notes,
        )
        try:
            return await self.repo.create(referrer)
        except IntegrityError:
            await self.db.rollback()
            existing = await self.repo.find_existing(
                hospital_id=hospital_id,
                phone=data.phone,
                internal_doctor_id=data.internal_doctor_id,
                name=name,
                referrer_type=referrer_type,
            )
            if existing:
                return existing
            raise

    async def resolve_for_patient(
        self,
        hospital_id: int,
        referred_by_id: int | None = None,
        referred_by: ReferrerInlineCreate | None = None,
    ) -> int | None:
        if referred_by_id:
            referrer = await self.repo.get_by_id(referred_by_id, hospital_id=hospital_id)
            if not referrer:
                raise NotFoundException("Referrer not found")
            return referrer.id
        if referred_by:
            referrer = await self.find_or_create(hospital_id, referred_by)
            return referrer.id
        return None

    async def create(
        self, data: ReferrerCreate, current_user=None, hospital_id: int | None = None
    ) -> ReferrerResponse:
        target_hospital_id = self._hospital_id(current_user, hospital_id)
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        referrer = await self.find_or_create(target_hospital_id, data)
        counts = await self.repo.patient_counts([referrer.id], hospital_id=target_hospital_id)
        return self._to_response(referrer, counts.get(referrer.id, 0))

    async def list_referrers(
        self,
        page: int = 1,
        size: int = 20,
        search: str | None = None,
        referrer_type: str | None = None,
        all_records: bool = False,
        current_user=None,
        hospital_id: int | None = None,
    ) -> PaginatedResult[ReferrerResponse]:
        target_hospital_id = resolve_tenant_id(current_user, hospital_id)
        skip = 0 if all_records else (page - 1) * size
        limit = None if all_records else size
        items = await self.repo.list_all(
            skip=skip,
            limit=limit,
            search=search,
            referrer_type=referrer_type,
            hospital_id=target_hospital_id,
        )
        total = await self.repo.count_all(
            search=search, referrer_type=referrer_type, hospital_id=target_hospital_id
        )
        counts = await self.repo.patient_counts(
            [r.id for r in items], hospital_id=target_hospital_id
        )
        responses = [self._to_response(r, counts.get(r.id, 0)) for r in items]
        effective_size = total if all_records else size
        effective_page = 1 if all_records else page
        return build_paginated_result(responses, total, effective_page, effective_size or 1)

    async def get_by_id(
        self, referrer_id: int, current_user=None, hospital_id: int | None = None
    ) -> ReferrerResponse:
        target_hospital_id = resolve_tenant_id(current_user, hospital_id)
        referrer = await self.repo.get_by_id(referrer_id, hospital_id=target_hospital_id)
        if not referrer:
            raise NotFoundException("Referrer not found")
        counts = await self.repo.patient_counts([referrer.id], hospital_id=target_hospital_id)
        return self._to_response(referrer, counts.get(referrer.id, 0))

    async def update(
        self,
        referrer_id: int,
        data: ReferrerUpdate,
        current_user=None,
        hospital_id: int | None = None,
    ) -> ReferrerResponse:
        target_hospital_id = self._hospital_id(current_user, hospital_id)
        referrer = await self.repo.get_by_id(referrer_id, hospital_id=target_hospital_id)
        if not referrer:
            raise NotFoundException("Referrer not found")

        payload = data.model_dump(exclude_unset=True)
        if "internal_doctor_id" in payload:
            await self._validate_internal_doctor(target_hospital_id, payload["internal_doctor_id"])
        if "phone" in payload:
            referrer.phone = payload.pop("phone")
            referrer.phone_key = self._phone_key(referrer.phone)
        for key, value in payload.items():
            setattr(referrer, key, value)
        try:
            referrer = await self.repo.update(referrer)
        except IntegrityError as exc:
            await self.db.rollback()
            raise BadRequestException("A referrer with this phone or doctor already exists") from exc
        counts = await self.repo.patient_counts([referrer.id], hospital_id=target_hospital_id)
        return self._to_response(referrer, counts.get(referrer.id, 0))
