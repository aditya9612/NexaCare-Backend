from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.dependencies import (
    resolve_tenant_id,
    validate_tenant_body_match,
)
from app.core.exceptions import BadRequestException, ConflictException, NotFoundException
from app.models.department_model import Department
from app.repositories.department_repository import DepartmentRepository
from app.schemas.department_schema import DepartmentCreate, DepartmentResponse, DepartmentUpdate
from app.utils.pagination import PaginatedResult, build_paginated_result


class DepartmentService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = DepartmentRepository(db)

    def _to_response(self, department: Department, staff_count: int = 0) -> DepartmentResponse:
        res = DepartmentResponse.model_validate(department)
        res.staff_linked = staff_count
        return res

    @staticmethod
    def _raise_integrity_conflict(
        exc: IntegrityError,
        department_name: str | None = None,
        department_code: str | None = None,
    ) -> None:
        """Map database duplicate-key IntegrityError into HTTP 409 without leaking raw SQL."""
        orig_msg = str(getattr(exc, "orig", exc)).lower()
        if "duplicate" in orig_msg or "unique" in orig_msg or "1062" in orig_msg:
            if department_code and ("uq_department_hospital_code" in orig_msg or "department_code" in orig_msg):
                raise ConflictException(f"Department with code '{department_code}' already exists") from exc
            if department_name:
                raise ConflictException(f"Department with name '{department_name}' already exists") from exc
            raise ConflictException("Department already exists in this hospital.") from exc
        raise BadRequestException("Unable to save department due to invalid data reference.") from exc

    async def _count_staff_for_department(self, department: Department) -> int:
        from app.models.staff_model import Staff

        stmt = select(func.count(Staff.id)).where(
            Staff.department_id == department.department_id,
            Staff.is_deleted.is_(False),
        )
        if department.hospital_id is not None:
            stmt = stmt.where(Staff.hospital_id == department.hospital_id)
        return await self.db.scalar(stmt) or 0

    async def create(self, data: DepartmentCreate, current_user=None, hospital_id: int | None = None) -> DepartmentResponse:
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for department creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        effective_hospital_id = target_hospital_id

        existing = await self.repo.get_by_name(data.department_name, hospital_id=effective_hospital_id)
        if existing:
            raise ConflictException(f"Department with name '{data.department_name}' already exists")

        if data.department_code:
            existing_code = await self.repo.get_by_code(data.department_code, hospital_id=effective_hospital_id)
            if existing_code:
                raise ConflictException(f"Department with code '{data.department_code}' already exists")

        department = Department(
            department_code=data.department_code,
            department_name=data.department_name,
            hospital_id=effective_hospital_id,
        )
        try:
            department = await self.repo.create(department)
        except IntegrityError as exc:
            await self.db.rollback()
            self._raise_integrity_conflict(
                exc,
                department_name=data.department_name,
                department_code=data.department_code,
            )
        return self._to_response(department, 0)

    async def get_by_id(
        self, department_id: int, current_user=None, hospital_id: int | None = None
    ) -> DepartmentResponse:
        effective_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)

        department = await self.repo.get_by_id(department_id, hospital_id=effective_hospital_id)
        if not department:
            raise NotFoundException(f"Department with ID {department_id} not found")

        staff_count = await self._count_staff_for_department(department)
        return self._to_response(department, staff_count)

    async def list_departments(
        self,
        page: int = 1,
        size: int = 20,
        search: str | None = None,
        all_records: bool = False,
        current_user=None,
        hospital_id: int | None = None,
    ) -> PaginatedResult[DepartmentResponse]:
        effective_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)

        if all_records:
            skip = 0
            limit = None
        else:
            skip = (page - 1) * size
            limit = size

        items = await self.repo.list_all(skip=skip, limit=limit, search=search, hospital_id=effective_hospital_id)
        total = await self.repo.count_all(search=search, hospital_id=effective_hospital_id)

        effective_size = total if (all_records and total > 0) else size
        effective_page = 1 if all_records else page

        # Batch fetch tenant-scoped staff counts for each department to avoid N+1 queries
        from app.models.staff_model import Staff

        dept_ids = [d.department_id for d in items]
        staff_counts: dict[tuple[int | None, int | None], int] = {}
        if dept_ids:
            stmt = (
                select(Staff.department_id, Staff.hospital_id, func.count(Staff.id))
                .where(Staff.department_id.in_(dept_ids), Staff.is_deleted.is_(False))
            )
            if effective_hospital_id is not None:
                stmt = stmt.where(Staff.hospital_id == effective_hospital_id)
            stmt = stmt.group_by(Staff.department_id, Staff.hospital_id)
            res = await self.db.execute(stmt)
            staff_counts = {(dept_id, hosp_id): count for dept_id, hosp_id, count in res.all()}

        return build_paginated_result(
            [self._to_response(item, staff_counts.get((item.department_id, item.hospital_id), 0)) for item in items],
            total,
            effective_page,
            effective_size,
        )

    async def update(
        self, department_id: int, data: DepartmentUpdate, current_user=None, hospital_id: int | None = None
    ) -> DepartmentResponse:
        effective_hospital_id = (
            hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        )

        department = await self.repo.get_by_id(department_id, hospital_id=effective_hospital_id)
        if not department:
            raise NotFoundException(f"Department with ID {department_id} not found")

        target_hospital_id = department.hospital_id
        if target_hospital_id is None:
            raise BadRequestException("Department is not assigned to a hospital tenant.")

        if data.department_code is not None:
            existing_code = await self.repo.get_by_code(data.department_code, hospital_id=target_hospital_id)
            if existing_code and existing_code.department_id != department_id:
                raise ConflictException(f"Department with code '{data.department_code}' already exists")
            department.department_code = data.department_code

        if data.department_name is not None:
            existing = await self.repo.get_by_name(data.department_name, hospital_id=target_hospital_id)
            if existing and existing.department_id != department_id:
                raise ConflictException(f"Department with name '{data.department_name}' already exists")
            department.department_name = data.department_name

        try:
            department = await self.repo.update(department)
        except IntegrityError as exc:
            await self.db.rollback()
            self._raise_integrity_conflict(
                exc,
                department_name=data.department_name or department.department_name,
                department_code=data.department_code or department.department_code,
            )

        staff_count = await self._count_staff_for_department(department)
        return self._to_response(department, staff_count)

    async def delete(self, department_id: int, current_user=None, hospital_id: int | None = None) -> None:
        effective_hospital_id = (
            hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        )

        department = await self.repo.get_by_id(department_id, hospital_id=effective_hospital_id)
        if not department:
            raise NotFoundException(f"Department with ID {department_id} not found")
        try:
            await self.repo.delete(department)
            await self.db.commit()
        except SQLAlchemyError as exc:
            await self.db.rollback()
            raise ConflictException(
                "Cannot delete department because it is referenced by other records (e.g., doctors, staff, or appointments)."
            ) from exc


