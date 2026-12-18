from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.constants import LabOrderStatus
from app.models.lab_model import LabReport, LabReportShareLog, LabTest, Sample, TestOrder, TestResult
from app.utils.helpers import utc_now


class LabTestRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_query(self, hospital_id: int | None = None):
        query = select(LabTest).where(LabTest.is_deleted.is_(False))
        if hospital_id is not None:
            query = query.where(LabTest.hospital_id == hospital_id)
        return query

    async def list_all(
        self, skip: int = 0, limit: int = 20, sort_by: str = "created_at",
        sort_order: str = "desc", category: str | None = None, doctor_id: int | None = None,
        department_id: int | None = None, hospital_id: int | None = None,
    ) -> list[LabTest]:
        query = self._base_query(hospital_id=hospital_id)
        if category:
            query = query.where(LabTest.category == category)
        if doctor_id is not None:
            query = query.where(or_(LabTest.doctor_id == doctor_id, LabTest.doctor_id.is_(None)))
        if department_id is not None:
            query = query.where(or_(LabTest.department_id == department_id, LabTest.department_id.is_(None)))
        column = getattr(LabTest, sort_by, LabTest.created_at)
        query = query.order_by(column.desc() if sort_order == "desc" else column.asc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_all(self, category: str | None = None, doctor_id: int | None = None, department_id: int | None = None, hospital_id: int | None = None) -> int:
        query = select(func.count()).select_from(LabTest).where(LabTest.is_deleted.is_(False))
        if hospital_id is not None:
            query = query.where(LabTest.hospital_id == hospital_id)
        if category:
            query = query.where(LabTest.category == category)
        if doctor_id is not None:
            query = query.where(or_(LabTest.doctor_id == doctor_id, LabTest.doctor_id.is_(None)))
        if department_id is not None:
            query = query.where(or_(LabTest.department_id == department_id, LabTest.department_id.is_(None)))
        return (await self.db.scalar(query)) or 0

    async def search(self, q: str, skip: int = 0, limit: int = 20, doctor_id: int | None = None, department_id: int | None = None, hospital_id: int | None = None) -> list[LabTest]:
        pattern = f"%{q.lower()}%"
        query = self._base_query(hospital_id=hospital_id).where(
            or_(
                func.lower(LabTest.test_name).like(pattern),
                func.lower(LabTest.test_code).like(pattern),
                func.lower(LabTest.category).like(pattern),
            )
        )
        if doctor_id is not None:
            query = query.where(or_(LabTest.doctor_id == doctor_id, LabTest.doctor_id.is_(None)))
        if department_id is not None:
            query = query.where(or_(LabTest.department_id == department_id, LabTest.department_id.is_(None)))
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_search(self, q: str, doctor_id: int | None = None, department_id: int | None = None, hospital_id: int | None = None) -> int:
        pattern = f"%{q.lower()}%"
        query = select(func.count()).select_from(LabTest).where(
            LabTest.is_deleted.is_(False),
            or_(
                func.lower(LabTest.test_name).like(pattern),
                func.lower(LabTest.test_code).like(pattern),
                func.lower(LabTest.category).like(pattern),
            )
        )
        if doctor_id is not None:
            query = query.where(or_(LabTest.doctor_id == doctor_id, LabTest.doctor_id.is_(None)))
        if department_id is not None:
            query = query.where(or_(LabTest.department_id == department_id, LabTest.department_id.is_(None)))
        return (await self.db.scalar(query)) or 0

    async def get_by_id(self, test_id: int, hospital_id: int | None = None) -> LabTest | None:
        result = await self.db.execute(self._base_query(hospital_id=hospital_id).where(LabTest.id == test_id))
        return result.scalar_one_or_none()

    async def get_by_ids(self, test_ids: list[int], hospital_id: int | None = None) -> list[LabTest]:
        if not test_ids:
            return []
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(LabTest.id.in_(test_ids))
        )
        return list(result.scalars().all())

    async def get_by_name(self, test_name: str, hospital_id: int | None = None) -> LabTest | None:
        if not test_name:
            return None
        query = self._base_query(hospital_id=hospital_id).where(func.lower(LabTest.test_name) == test_name.strip().lower()).limit(1)
        result = await self.db.execute(query)
        return result.scalars().first()

    async def create(self, test: LabTest) -> LabTest:
        self.db.add(test)
        await self.db.flush()
        await self.db.refresh(test)
        return test

    async def update(self, test: LabTest) -> LabTest:
        await self.db.flush()
        await self.db.refresh(test)
        return test

    async def soft_delete(self, test: LabTest) -> None:
        test.is_deleted = True
        test.deleted_at = utc_now()
        await self.db.flush()


class TestOrderRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_query(self, hospital_id: int | None = None):
        from app.models.lab_model import LabTest
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.models.department_model import Department
        from app.models.user_model import User
        query = (
            select(TestOrder)
            .where(TestOrder.is_deleted.is_(False))
            .options(
                selectinload(TestOrder.lab_test),
                selectinload(TestOrder.patient),
                selectinload(TestOrder.doctor),
                selectinload(TestOrder.department),
                selectinload(TestOrder.created_by_user),
                selectinload(TestOrder.samples).selectinload(Sample.collected_by_user),
            )
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        return query

    def _apply_order_filters(
        self,
        query,
        *,
        status: str | None = None,
        patient_id: int | list[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
    ):
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        if status:
            s_clean = status.strip().lower()
            if s_clean == "pending":
                query = query.where(func.lower(TestOrder.status).in_(["pending", "ordered"]))
            elif s_clean == "in_progress":
                query = query.where(
                    func.lower(TestOrder.status).in_(
                        ["in_progress", "sample_collected", "technician_verified"]
                    )
                )
            else:
                query = query.where(func.lower(TestOrder.status) == s_clean)
        if patient_id is not None:
            if isinstance(patient_id, list):
                query = query.where(TestOrder.patient_id.in_(patient_id))
            else:
                query = query.where(TestOrder.patient_id == patient_id)
        if doctor_id is not None:
            query = query.where(TestOrder.doctor_id == doctor_id)
        if department_id is not None:
            query = query.where(TestOrder.department_id == department_id)
        if priority:
            query = query.where(TestOrder.priority == priority)
        if search:
            s = f"%{search.strip()}%"
            from app.models.patient_model import Patient
            from app.models.lab_model import LabTest

            query = query.outerjoin(Patient, TestOrder.patient_id == Patient.id).outerjoin(
                LabTest, TestOrder.lab_test_id == LabTest.id
            ).where(
                (TestOrder.order_number.ilike(s))
                | (Patient.first_name.ilike(s))
                | (Patient.last_name.ilike(s))
                | (Patient.patient_code.ilike(s))
                | (LabTest.test_name.ilike(s))
                | (LabTest.test_code.ilike(s))
            )
        return query

    async def list_all(
        self,
        skip: int = 0,
        limit: int = 20,
        status: str | None = None,
        patient_id: int | list[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
    ) -> list[TestOrder]:
        query = self._apply_order_filters(
            self._base_query(),
            status=status,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        result = await self.db.execute(
            query.order_by(TestOrder.ordered_at.desc(), TestOrder.id.desc())
            .offset(skip)
            .limit(limit)
        )
        return list(result.scalars().unique().all())

    async def count_all(
        self,
        status: str | None = None,
        patient_id: int | list[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count(func.distinct(TestOrder.id))).select_from(TestOrder).where(
            TestOrder.is_deleted.is_(False)
        )
        query = self._apply_order_filters(
            query,
            status=status,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        return (await self.db.scalar(query)) or 0

    async def count_distinct_patients(
        self,
        status: str | None = None,
        patient_id: int | list[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count(func.distinct(TestOrder.patient_id))).select_from(TestOrder).where(
            TestOrder.is_deleted.is_(False)
        )
        query = self._apply_order_filters(
            query,
            status=status,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        return int((await self.db.scalar(query)) or 0)

    async def list_grouped_patient_ids(
        self,
        skip: int = 0,
        limit: int = 20,
        status: str | None = None,
        patient_id: int | list[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
    ) -> list[int]:
        latest_ordered = func.max(TestOrder.ordered_at).label("latest_ordered_at")
        latest_id = func.max(TestOrder.id).label("latest_order_id")
        query = (
            select(TestOrder.patient_id, latest_ordered, latest_id)
            .select_from(TestOrder)
            .where(TestOrder.is_deleted.is_(False))
        )
        query = self._apply_order_filters(
            query,
            status=status,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        query = (
            query.group_by(TestOrder.patient_id)
            .order_by(latest_ordered.desc(), latest_id.desc())
            .offset(skip)
            .limit(limit)
        )
        res = await self.db.execute(query)
        return [int(row[0]) for row in res.all()]

    async def list_orders_for_patients(
        self,
        patient_ids: list[int],
        *,
        status: str | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
    ) -> list[TestOrder]:
        if not patient_ids:
            return []
        query = self._apply_order_filters(
            self._base_query(),
            status=status,
            patient_id=patient_ids,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        result = await self.db.execute(
            query.order_by(TestOrder.ordered_at.desc(), TestOrder.id.desc())
        )
        return list(result.scalars().unique().all())

    async def get_status_counts(
        self,
        patient_id: int | list[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
    ) -> dict[str, int]:
        status_lower = func.lower(TestOrder.status)
        query = (
            select(
                func.coalesce(
                    func.sum(case((status_lower.in_(["ordered", "pending"]), 1), else_=0)),
                    0,
                ).label("pending"),
                func.coalesce(
                    func.sum(case((status_lower.in_(["in_progress", "sample_collected", "technician_verified"]), 1), else_=0)),
                    0,
                ).label("in_progress"),
                func.coalesce(
                    func.sum(case((status_lower == "completed", 1), else_=0)),
                    0,
                ).label("completed"),
                func.coalesce(
                    func.sum(case((status_lower == "approved", 1), else_=0)),
                    0,
                ).label("approved"),
            )
            .select_from(TestOrder)
            .where(TestOrder.is_deleted.is_(False))
        )
        query = self._apply_order_filters(
            query,
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )

        res = await self.db.execute(query)
        row = res.one()
        if hasattr(row, "_mapping"):
            m = row._mapping
            return {
                "pending": int(m.get("pending", 0) or 0),
                "in_progress": int(m.get("in_progress", 0) or 0),
                "completed": int(m.get("completed", 0) or 0),
                "approved": int(m.get("approved", 0) or 0),
            }
        return {
            "pending": int(getattr(row, "pending", 0) or 0),
            "in_progress": int(getattr(row, "in_progress", 0) or 0),
            "completed": int(getattr(row, "completed", 0) or 0),
            "approved": int(getattr(row, "approved", 0) or 0),
        }

    async def get_by_id(self, order_id: int, hospital_id: int | None = None) -> TestOrder | None:
        result = await self.db.execute(self._base_query(hospital_id=hospital_id).where(TestOrder.id == order_id))
        return result.scalar_one_or_none()

    async def get_by_ids(self, order_ids: list[int], hospital_id: int | None = None) -> list[TestOrder]:
        if not order_ids:
            return []
        result = await self.db.execute(
            self._base_query(hospital_id=hospital_id).where(TestOrder.id.in_(order_ids))
        )
        return list(result.scalars().unique().all())

    async def get_active_order_by_patient_and_test(
        self, patient_id: int, lab_test_id: int, hospital_id: int | None = None
    ) -> TestOrder | None:
        active_statuses = [
            LabOrderStatus.ORDERED,
            LabOrderStatus.SAMPLE_COLLECTED,
            LabOrderStatus.IN_PROGRESS,
        ]
        query = (
            self._base_query(hospital_id=hospital_id)
            .where(
                TestOrder.patient_id == patient_id,
                TestOrder.lab_test_id == lab_test_id,
                TestOrder.status.in_(active_statuses),
            )
            .limit(1)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_active_orders_by_patient_and_tests(
        self, patient_id: int, lab_test_ids: list[int], hospital_id: int | None = None
    ) -> list[TestOrder]:
        if not lab_test_ids:
            return []
        active_statuses = [
            LabOrderStatus.ORDERED,
            LabOrderStatus.SAMPLE_COLLECTED,
            LabOrderStatus.IN_PROGRESS,
        ]
        query = self._base_query(hospital_id=hospital_id).where(
            TestOrder.patient_id == patient_id,
            TestOrder.lab_test_id.in_(lab_test_ids),
            TestOrder.status.in_(active_statuses),
        )
        result = await self.db.execute(query)
        return list(result.scalars().unique().all())

    async def create(self, order: TestOrder) -> TestOrder:
        self.db.add(order)
        await self.db.flush()
        await self.db.refresh(order)
        return order

    async def update(self, order: TestOrder) -> TestOrder:
        await self.db.flush()
        await self.db.refresh(order)
        return order

    async def soft_delete(self, order: TestOrder) -> None:
        order.is_deleted = True
        order.deleted_at = utc_now()
        await self.db.flush()

    async def get_all_active(
        self,
        status: str | None = None,
        patient_id: int | list[int] | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        hospital_id: int | None = None,
    ) -> list[TestOrder]:
        query = self._base_query(hospital_id=hospital_id)
        if status:
            query = query.where(TestOrder.status == status)
        if patient_id is not None:
            if isinstance(patient_id, list):
                query = query.where(TestOrder.patient_id.in_(patient_id))
            else:
                query = query.where(TestOrder.patient_id == patient_id)
        if doctor_id is not None:
            query = query.where(TestOrder.doctor_id == doctor_id)
        if department_id is not None:
            query = query.where(TestOrder.department_id == department_id)
        result = await self.db.execute(query.order_by(TestOrder.ordered_at.desc(), TestOrder.id.desc()))
        return list(result.scalars().unique().all())


class SampleRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _apply_filters(
        self,
        query,
        status: str | None = None,
        department_id: int | None = None,
        hospital_id: int | None = None,
    ):
        query = query.join(TestOrder, Sample.test_order_id == TestOrder.id).where(
            TestOrder.is_deleted.is_(False)
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        if status:
            query = query.where(func.lower(Sample.status) == status.strip().lower())
        if department_id:
            query = query.where(TestOrder.department_id == department_id)
        return query

    async def list_all(
        self,
        skip: int = 0,
        limit: int = 20,
        status: str | None = None,
        department_id: int | None = None,
        hospital_id: int | None = None,
    ) -> list[Sample]:
        query = self._apply_filters(
            select(Sample),
            status=status,
            department_id=department_id,
            hospital_id=hospital_id,
        )
        result = await self.db.execute(query.order_by(Sample.created_at.desc()).offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_all(
        self,
        status: str | None = None,
        department_id: int | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = self._apply_filters(
            select(func.count()).select_from(Sample),
            status=status,
            department_id=department_id,
            hospital_id=hospital_id,
        )
        return (await self.db.scalar(query)) or 0

    async def get_by_id(self, sample_id: int, hospital_id: int | None = None) -> Sample | None:
        query = select(Sample).where(Sample.id == sample_id)
        if hospital_id is not None:
            query = query.join(TestOrder, Sample.test_order_id == TestOrder.id).where(TestOrder.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none() 

    async def get_by_test_order(self, test_order_id: int, hospital_id: int | None = None) -> Sample | None:
        query = select(Sample).where(Sample.test_order_id == test_order_id)
        if hospital_id is not None:
            query = query.join(TestOrder, Sample.test_order_id == TestOrder.id).where(TestOrder.hospital_id == hospital_id)
        result = await self.db.execute(
            query.order_by(Sample.created_at.desc()).limit(1)
        )
        return result.scalar_one_or_none()       

    async def create(self, sample: Sample) -> Sample:
        self.db.add(sample)
        await self.db.flush()
        await self.db.refresh(sample)
        return sample

    async def update(self, sample: Sample) -> Sample:
        await self.db.flush()
        await self.db.refresh(sample)
        return sample  

    async def delete(self, sample: Sample) -> None:
        await self.db.delete(sample)
        await self.db.flush()       


class TestResultRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_all(
        self,
        skip: int = 0,
        limit: int = 20,
        test_order_id: int | None = None,
        is_critical: bool | None = None,
        department_id: int | None = None,
        hospital_id: int | None = None,
    ) -> list[TestResult]:
        query = (
            select(TestResult)
            .join(TestOrder, TestResult.test_order_id == TestOrder.id)
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        if test_order_id:
            query = query.where(TestResult.test_order_id == test_order_id)
        if is_critical is not None:
            query = query.where(TestResult.is_critical.is_(is_critical))
        if department_id:
            query = query.where(TestOrder.department_id == department_id)    
        result = await self.db.execute(query.order_by(TestResult.created_at.desc()).offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_all(
        self,
        test_order_id: int | None = None,
        is_critical: bool | None = None,
        department_id: int | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = (
            select(func.count())
            .select_from(TestResult)
            .join(TestOrder, TestResult.test_order_id == TestOrder.id)
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        if test_order_id:
            query = query.where(TestResult.test_order_id == test_order_id)
        if is_critical is not None:
            query = query.where(TestResult.is_critical.is_(is_critical))
        if department_id:
            query = query.where(TestOrder.department_id == department_id)
        return (await self.db.scalar(query)) or 0

    async def get_by_test_order(self, test_order_id: int, hospital_id: int | None = None) -> TestResult | None:
        query = select(TestResult).where(TestResult.test_order_id == test_order_id)
        if hospital_id is not None:
            query = query.join(TestOrder, TestResult.test_order_id == TestOrder.id).where(TestOrder.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()    

    async def create(self, result: TestResult) -> TestResult:
        self.db.add(result)
        await self.db.flush()
        await self.db.refresh(result)
        return result

    async def get_by_id(self, result_id: int, hospital_id: int | None = None) -> TestResult | None:
        query = select(TestResult).where(TestResult.id == result_id)
        if hospital_id is not None:
            query = query.join(TestOrder, TestResult.test_order_id == TestOrder.id).where(TestOrder.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def update(self, result: TestResult) -> TestResult:
        await self.db.flush()
        await self.db.refresh(result)
        return result    

    async def get_critical_alerts(
        self,
        skip: int = 0,
        limit: int = 50,
        current_user_id: int | None = None,
        department_id: int | None = None,
        hospital_id: int | None = None,
    ) -> list[TestResult]:
        query = (
            select(TestResult)
            .join(TestOrder, TestResult.test_order_id == TestOrder.id)
            .where(TestResult.is_critical.is_(True))
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)

        if current_user_id and department_id:
            query = query.where(
                or_(
                    TestResult.entered_by == current_user_id,
                    TestOrder.department_id == department_id,
                )
            )
        elif current_user_id:
            query = query.where(TestResult.entered_by == current_user_id)
        elif department_id:
            query = query.where(TestOrder.department_id == department_id)

        result = await self.db.execute(
            query.order_by(TestResult.created_at.desc()).offset(skip).limit(limit)
        )
        return list(result.scalars().all())


class LabReportRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_all(
       self,
       skip: int = 0,
       limit: int = 20,
       status: str | None = None,
       department_id: int | None = None,
       generated_by: int | None = None,
       doctor_id: int | None = None,
       hospital_id: int | None = None,
    ) -> list[LabReport]:
        query = (
           select(LabReport)
           .join(TestOrder, LabReport.test_order_id == TestOrder.id)
           .where(TestOrder.is_deleted.is_(False))
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)

        if status:
            query = query.where(LabReport.status == status)

        if doctor_id:
            query = query.where(TestOrder.doctor_id == doctor_id)
        elif department_id and generated_by:
            query = query.where(
                or_(
                    TestOrder.department_id == department_id,
                    LabReport.generated_by == generated_by,
                )
            )
        elif department_id:
            query = query.where(TestOrder.department_id == department_id)
        elif generated_by:
            query = query.where(LabReport.generated_by == generated_by) 

        result = await self.db.execute(
            query.order_by(LabReport.created_at.desc()).offset(skip).limit(limit)
        )
        return list(result.scalars().all())

    async def count_all(
        self,
        status: str | None = None,
        department_id: int | None = None,
        generated_by: int | None = None,
        doctor_id: int | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = (
            select(func.count())
            .select_from(LabReport)
            .join(TestOrder, LabReport.test_order_id == TestOrder.id)
            .where(TestOrder.is_deleted.is_(False))
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)

        if status:
            query = query.where(LabReport.status == status)

        if doctor_id:
            query = query.where(TestOrder.doctor_id == doctor_id)
        elif department_id and generated_by:
            query = query.where(
                or_(
                    TestOrder.department_id == department_id,
                    LabReport.generated_by == generated_by,
                )
            )
        elif department_id:
            query = query.where(TestOrder.department_id == department_id)
        elif generated_by:
            query = query.where(LabReport.generated_by == generated_by)
        
        return (await self.db.scalar(query)) or 0
      
    async def get_by_id(self, report_id: int, hospital_id: int | None = None) -> LabReport | None:
        query = select(LabReport).where(LabReport.id == report_id)
        if hospital_id is not None:
            query = query.join(TestOrder, LabReport.test_order_id == TestOrder.id).where(TestOrder.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def create(self, report: LabReport) -> LabReport:
        self.db.add(report)
        await self.db.flush()
        await self.db.refresh(report)
        return report

    async def update(self, report: LabReport) -> LabReport:
        await self.db.flush()
        await self.db.refresh(report)
        return report

    async def delete(self, report: LabReport) -> None:
        await self.db.delete(report)
        await self.db.flush()

    async def reject_report(
        self,
        report_id: int,
        remarks: str,
        rejected_by: int,
        hospital_id: int | None = None,
    ) -> LabReport | None:
        report = await self.get_by_id(report_id, hospital_id=hospital_id)
        if not report:
            return None
        from app.core.constants import LabReportStatus
        report.status = LabReportStatus.REJECTED
        report.remarks = remarks
        await self.db.flush()
        await self.db.refresh(report)
        return report


    async def get_upcoming_lab_reports(
        self,
        doctor_id: int | list[int] | tuple[int, ...] | set[int],
        limit: int = 10,
        hospital_id: int | None = None,
    ) -> list[LabReport]:
        from app.core.constants import LabReportStatus
        from app.models.patient_model import Patient

        if isinstance(doctor_id, (list, tuple, set)):
            doctor_ids = list(doctor_id)
            if not doctor_ids:
                return []
            doctor_filter = TestOrder.doctor_id.in_(doctor_ids)
        else:
            doctor_filter = TestOrder.doctor_id == doctor_id

        query = (
            select(LabReport)
            .join(TestOrder, LabReport.test_order_id == TestOrder.id)
            .join(Patient, TestOrder.patient_id == Patient.id)
            .where(
                doctor_filter,
                TestOrder.is_deleted.is_(False),
                Patient.is_deleted.is_(False),
                LabReport.status == LabReportStatus.PENDING_APPROVAL
            )
        )
        if hospital_id is not None:
            query = query.where(TestOrder.hospital_id == hospital_id)
        query = query.order_by(LabReport.created_at.desc()).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all())


class LabReportShareLogRepository:
    """Persistence and tenant-scoped lookup for lab report sharing history."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(self, log_entry: LabReportShareLog) -> LabReportShareLog:
        self.db.add(log_entry)
        await self.db.flush()
        await self.db.refresh(log_entry)
        return log_entry

    @staticmethod
    def _apply_filters(
        query,
        *,
        hospital_id: int | None = None,
        report_id: int | None = None,
        patient_id: int | None = None,
        patient_ids: list[int] | None = None,
        sharing_method: str | None = None,
        delivery_status: str | None = None,
    ):
        if hospital_id is not None:
            query = query.where(LabReportShareLog.hospital_id == hospital_id)
        if report_id is not None:
            query = query.where(LabReportShareLog.report_id == report_id)
        if patient_id is not None:
            query = query.where(LabReportShareLog.patient_id == patient_id)
        if patient_ids is not None:
            query = query.where(LabReportShareLog.patient_id.in_(patient_ids))
        if sharing_method:
            query = query.where(func.lower(LabReportShareLog.sharing_method) == sharing_method.strip().lower())
        if delivery_status:
            query = query.where(func.lower(LabReportShareLog.delivery_status) == delivery_status.strip().lower())
        return query

    async def list_all(
        self,
        *,
        hospital_id: int | None = None,
        report_id: int | None = None,
        patient_id: int | None = None,
        patient_ids: list[int] | None = None,
        sharing_method: str | None = None,
        delivery_status: str | None = None,
        skip: int = 0,
        limit: int = 50,
    ) -> list[LabReportShareLog]:
        query = select(LabReportShareLog).options(
            selectinload(LabReportShareLog.shared_by_user),
            selectinload(LabReportShareLog.patient),
            selectinload(LabReportShareLog.report),
        )
        query = self._apply_filters(
            query,
            hospital_id=hospital_id,
            report_id=report_id,
            patient_id=patient_id,
            patient_ids=patient_ids,
            sharing_method=sharing_method,
            delivery_status=delivery_status,
        )
        query = query.order_by(LabReportShareLog.shared_at.desc(), LabReportShareLog.id.desc())
        result = await self.db.execute(query.offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_all(
        self,
        *,
        hospital_id: int | None = None,
        report_id: int | None = None,
        patient_id: int | None = None,
        patient_ids: list[int] | None = None,
        sharing_method: str | None = None,
        delivery_status: str | None = None,
    ) -> int:
        query = select(func.count()).select_from(LabReportShareLog)
        query = self._apply_filters(
            query,
            hospital_id=hospital_id,
            report_id=report_id,
            patient_id=patient_id,
            patient_ids=patient_ids,
            sharing_method=sharing_method,
            delivery_status=delivery_status,
        )
        return (await self.db.scalar(query)) or 0

    async def list_by_report_id(
        self,
        report_id: int,
        *,
        hospital_id: int | None = None,
        skip: int = 0,
        limit: int = 50,
    ) -> list[LabReportShareLog]:
        return await self.list_all(
            hospital_id=hospital_id,
            report_id=report_id,
            skip=skip,
            limit=limit,
        )

    async def count_by_report_id(
        self,
        report_id: int,
        *,
        hospital_id: int | None = None,
    ) -> int:
        return await self.count_all(
            hospital_id=hospital_id,
            report_id=report_id,
        )
