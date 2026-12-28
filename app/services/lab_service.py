import asyncio
import html
import os
import math
from datetime import datetime, timezone
from typing import Any
import aiofiles
from uuid import uuid4
from fastapi import UploadFile

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from app.core.constants import LabOrderStatus, LabReportStatus, SampleStatus, UserRole
from app.core.exceptions import BadRequestException, NotFoundException, ForbiddenException, ConflictException
from app.models.lab_model import LabReport, LabReportShareLog, LabTest, Sample, TestOrder, TestResult
from app.models.staff_model import Staff
from app.repositories.audit_repository import AuditRepository
from app.repositories.department_repository import DepartmentRepository
from app.repositories.lab_repository import (
    LabReportRepository,
    LabReportShareLogRepository,
    LabTestRepository,
    SampleRepository,
    TestOrderRepository,
    TestResultRepository,
)
from app.services.notification_service import NotificationService
from app.schemas.lab_schema import (
    CriticalAlert,
    LabReportApprove,
    LabReportTechnicianVerifyRequest,
    LabReportDoctorVerifyRequest,
    RejectLabReportRequest,
    LabReportCreate,
    LabReportResponse,
    LabReportSendEmailRequest,
    LabReportSendEmailResponse,
    LabReportShareHistoryItem,
    LabReportShareHistoryResponse,
    LabTestCreate,
    LabTestResponse,
    LabTestUpdate,
    SampleCreate,
    SampleUpdate,
    SampleResponse,
    TestOrderCreate,
    TestOrderUpdate,
    TestOrderResponse,
    TestOrderListResponse,
    GroupedTestOrderListResponse,
    PatientLabOrderGroup,
    PatientGroupedTestOrderItem,
    TestOrderStatusCounts,
    TestResultCreate,
    TestResultResponse,
)

from app.utils.helpers import format_datetime_ist_12h, generate_lab_order_number, generate_lab_report_number, generate_lab_test_code, generate_sample_code, utc_now
from app.utils.pagination import PaginatedResult, build_paginated_result
from app.utils.pdf_generator import generate_lab_report_html

_LAB_REPORT_GEN_LOCKS: dict[int, asyncio.Lock] = {}


class LabService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.test_repo = LabTestRepository(db)
        self.order_repo = TestOrderRepository(db)
        self.sample_repo = SampleRepository(db)
        self.result_repo = TestResultRepository(db)
        self.report_repo = LabReportRepository(db)
        self.share_log_repo = LabReportShareLogRepository(db)
        self.audit_repo = AuditRepository(db)
        self.dept_repo = DepartmentRepository(db)

    async def _validate_department(self, department_id: int | None) -> None:
        if department_id is not None:
            dept = await self.dept_repo.get_by_id(department_id)
            if not dept:
                raise NotFoundException(f"Department with ID {department_id} not found")

    async def _is_admin_user(self, user_or_id) -> bool:
        from app.models.user_model import User
        from app.models.role_model import Role
        from app.core.constants import UserRole
        from sqlalchemy import select
        from sqlalchemy.orm import joinedload

        admin_roles_clean = {r.strip().lower().replace("_", " ") for r in UserRole.ADMIN_ROLES} | {"admin", "superadmin", "hospitaladmin", "super admin", "hospital admin"}

        # Fast in-memory role check when User object is provided
        if isinstance(user_or_id, User):
            if user_or_id.role and user_or_id.role.name:
                role_name = user_or_id.role.name
                clean_role = role_name.strip().lower().replace("_", " ")
                return role_name in UserRole.ADMIN_ROLES or clean_role in admin_roles_clean
            user_id = user_or_id.id
        else:
            user_id = user_or_id

        user = await self.db.scalar(
            select(User).options(joinedload(User.role)).where(User.id == user_id)
        )
        if not user:
            return False

        role_name = ""
        if user.role and user.role.name:
            role_name = user.role.name
        elif user.role_id:
            role = await self.db.get(Role, user.role_id)
            if role and role.name:
                role_name = role.name

        if not role_name:
            return False

        clean_role = role_name.strip().lower().replace("_", " ")
        return role_name in UserRole.ADMIN_ROLES or clean_role in admin_roles_clean

    async def _validate_doctor_department(self, user_id: int, department_id: int, current_user = None) -> None:
        if await self._is_admin_user(current_user or user_id):
            return

        from sqlalchemy import select
        from app.models.doctor_model import Doctor
        from app.models.user_model import User
        from app.models.role_model import Role
        from app.core.constants import UserRole
        from sqlalchemy.orm import joinedload

        user = await self.db.scalar(
            select(User).options(joinedload(User.role)).where(User.id == user_id)
        )
        role_name = ""
        if current_user and getattr(current_user, "role", None):
            r = getattr(current_user, "role")
            role_name = getattr(r, "name", None) or (r if isinstance(r, str) else "")
        elif user and user.role and getattr(user.role, "name", None):
            role_name = user.role.name if isinstance(user.role.name, str) else ""
        elif user and user.role_id:
            role = await self.db.get(Role, user.role_id)
            if role and getattr(role, "name", None):
                role_name = role.name if isinstance(role.name, str) else ""

        clean_role = str(role_name).strip().lower().replace("_", " ")
        is_doctor = clean_role in {"doctor"} or role_name == UserRole.DOCTOR

        result = await self.db.execute(
            select(Doctor).where(
                Doctor.user_id == user_id,
                Doctor.is_deleted == False
            )
        )
        doctor = result.scalar_one_or_none()
        if doctor and is_doctor:
            if doctor.department_id != department_id:
                raise ForbiddenException("Doctors can only create/update lab tests for their own department")

    async def _notify_report_technicians_safe(
        self,
        report: LabReport,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str,
        priority: str = "NORMAL",
        include_report_actors: bool = True,
    ) -> None:
        """Notify report technicians and tenant lab team defensively without failing report actions."""
        try:
            notif_service = NotificationService(self.db)
            target_hid = hospital_id if hospital_id is not None else getattr(report, "hospital_id", None)
            notified_ids: set[int] = set()
            if include_report_actors:
                for uid in (getattr(report, "technician_verified_by", None), getattr(report, "generated_by", None)):
                    if uid and uid not in notified_ids:
                        notified_ids.add(uid)
                        await notif_service.dispatch_notification(
                            user_id=uid,
                            title=title,
                            message=message,
                            notification_type=notification_type,
                            reference_type="LAB_REPORT",
                            reference_id=report.id,
                            priority=priority,
                            hospital_id=target_hid,
                        )

            await notif_service.notify_lab_technicians(
                hospital_id=target_hid,
                title=title,
                message=message,
                notification_type=notification_type,
                reference_type="LAB_REPORT",
                reference_id=report.id,
                priority=priority,
                exclude_user_ids=notified_ids,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to dispatch lab technician report notification (%s): %s",
                notification_type,
                exc,
            )

    # --- Lab Test Catalog ---
    async def create_test(self, data: LabTestCreate, user_id: int, current_user = None, hospital_id: int | None = None) -> LabTestResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for lab test creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        normalized_name = (data.test_name or "").strip()
        if not normalized_name:
            raise BadRequestException("Test name cannot be blank.")

        existing_test = await self.test_repo.get_by_name(normalized_name, hospital_id=hospital_id)
        if existing_test:
            raise BadRequestException("Lab test with this name already exists.")

        from app.models.doctor_model import Doctor
        from app.models.staff_model import Staff
        from app.models.department_model import Department
        from app.models.user_model import User
        from sqlalchemy import select, or_, func

        is_admin = await self._is_admin_user(current_user or user_id)

        # 1. Resolve doctor_id (save explicit ID if provided, otherwise doctor profile if doctor logged in, else None)
        doctor_id = None
        if data.doctor_id is not None:
            doc_stmt = select(Doctor).where(Doctor.id == data.doctor_id, Doctor.is_deleted == False)
            if hospital_id is not None:
                doc_stmt = doc_stmt.where(Doctor.hospital_id == hospital_id)
            matched_doc = (await self.db.execute(doc_stmt)).scalar_one_or_none()
            if not matched_doc:
                raise NotFoundException("Doctor not found in this hospital")
            doctor_id = matched_doc.id
        elif not is_admin:
            result = await self.db.execute(
                select(Doctor).where(Doctor.user_id == user_id, Doctor.is_deleted == False)
            )
            doctor = result.scalar_one_or_none()
            if doctor:
                doctor_id = doctor.id

        # 2. Resolve department_id (Strict: save explicit ID if provided, if null keep null)
        department_id = data.department_id
        if department_id is not None:
            await self._validate_department(department_id)
            await self._validate_doctor_department(user_id, department_id, current_user=current_user)

        dump = data.model_dump()
        dump["test_name"] = normalized_name
        dump["department_id"] = department_id
        dump["doctor_id"] = doctor_id
        catalog_status = dump.pop("catalog_status", None)
        if catalog_status is not None:
            dump["is_active"] = str(catalog_status).strip().lower() in ("active", "true", "1")
        dump["hospital_id"] = hospital_id
        from sqlalchemy.exc import IntegrityError
        test = LabTest(test_code=generate_lab_test_code(), **dump)
        try:
            test = await self.test_repo.create(test)
        except IntegrityError:
            await self.db.rollback()
            raise BadRequestException("Lab test with this name already exists.")

        await self.audit_repo.create("create", "lab", user_id=user_id, resource_id=str(test.id))
        return LabTestResponse.model_validate(test)

    async def list_tests(
        self, page: int = 1, size: int = 20, sort_by: str = "created_at",
        sort_order: str = "desc", category: str | None = None, doctor_id: int | None = None,
        department_id: int | None = None, current_user = None
    ):
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.test_repo.list_all(
            skip=skip, limit=size, sort_by=sort_by,
            sort_order=sort_order, category=category, doctor_id=doctor_id,
            department_id=department_id, hospital_id=hospital_id,
        )
        total = await self.test_repo.count_all(
            category=category, doctor_id=doctor_id,
            department_id=department_id, hospital_id=hospital_id,
        )
        return build_paginated_result([LabTestResponse.model_validate(t) for t in items], total, page, size)

    async def search_tests(
        self, q: str, page: int = 1, size: int = 20, doctor_id: int | None = None,
        department_id: int | None = None, current_user = None
    ):
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.test_repo.search(
            q, skip=skip, limit=size, doctor_id=doctor_id,
            department_id=department_id, hospital_id=hospital_id,
        )
        total = await self.test_repo.count_search(
            q, doctor_id=doctor_id, department_id=department_id, hospital_id=hospital_id,
        )
        return build_paginated_result([LabTestResponse.model_validate(t) for t in items], total, page, size)

    async def get_test(self, test_id: int, current_user = None) -> LabTestResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        test = await self.test_repo.get_by_id(test_id, hospital_id=hospital_id)
        if not test:
            raise NotFoundException("Lab test not found")
        return LabTestResponse.model_validate(test)

    async def update_test(self, test_id: int, data: LabTestUpdate, user_id: int, current_user = None, hospital_id: int | None = None) -> LabTestResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        test = await self.test_repo.get_by_id(test_id, hospital_id=target_hospital_id)
        if not test:
            raise NotFoundException("Lab test not found")

        if target_hospital_id and getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)

        from app.models.doctor_model import Doctor
        from sqlalchemy import select

        is_admin = await self._is_admin_user(current_user or user_id)
        if not is_admin:
            result = await self.db.execute(
                select(Doctor).where(Doctor.user_id == user_id, Doctor.is_deleted == False)
            )
            doctor = result.scalar_one_or_none()
            if doctor and test.doctor_id and test.doctor_id != doctor.id:
                raise ForbiddenException("Doctors can only update lab tests generated by themselves")

        if data.department_id is not None:
            await self._validate_department(data.department_id)
            await self._validate_doctor_department(user_id, data.department_id, current_user=current_user)
        elif test.department_id is None:
            raise BadRequestException("Department ID is required to update lab test.")

        if data.doctor_id is not None:
            doc_stmt = select(Doctor).where(Doctor.id == data.doctor_id, Doctor.is_deleted == False)
            if hospital_id is not None:
                doc_stmt = doc_stmt.where(Doctor.hospital_id == hospital_id)
            matched_doc = (await self.db.execute(doc_stmt)).scalar_one_or_none()
            if not matched_doc:
                raise NotFoundException("Doctor not found in this hospital")

        update_dump = data.model_dump(exclude_unset=True)
        if "catalog_status" in update_dump:
            c_status = update_dump.pop("catalog_status")
            if c_status is not None:
                update_dump["is_active"] = str(c_status).strip().lower() in ("active", "true", "1")
        for key, value in update_dump.items():
            setattr(test, key, value)
        test = await self.test_repo.update(test)
        await self.audit_repo.create("update", "lab", user_id=user_id, resource_id=str(test.id))
        return LabTestResponse.model_validate(test)

    async def delete_test(self, test_id: int, user_id: int, current_user = None, hospital_id: int | None = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        test = await self.test_repo.get_by_id(test_id, hospital_id=target_hospital_id)
        if not test:
            raise NotFoundException("Lab test not found")

        from app.models.doctor_model import Doctor
        from sqlalchemy import select

        is_admin = await self._is_admin_user(current_user or user_id)
        if not is_admin:
            result = await self.db.execute(
                select(Doctor).where(Doctor.user_id == user_id, Doctor.is_deleted == False)
            )
            doctor = result.scalar_one_or_none()
            if doctor and test.doctor_id and test.doctor_id != doctor.id:
                raise ForbiddenException("Doctors can only delete lab tests generated by themselves")

        await self.test_repo.soft_delete(test)
        await self.audit_repo.create("delete", "lab", user_id=user_id, resource_id=str(test.id))

    # --- Test Orders ---
    async def create_order(
        self,
        data: TestOrderCreate,
        user_id: int,
        current_user = None,
        hospital_id: int | None = None,
    ) -> list[TestOrderResponse]:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for lab order creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        from sqlalchemy import select

        requested_test_ids: list[int] = list(getattr(data, "lab_test_ids", None) or [])
        if not requested_test_ids:
            raise BadRequestException("At least one lab test ID is required.")
        if any(not isinstance(tid, int) or tid <= 0 for tid in requested_test_ids):
            raise BadRequestException("All lab test IDs must be positive integers.")
        if len(set(requested_test_ids)) != len(requested_test_ids):
            raise BadRequestException("Duplicate lab test IDs are not allowed in the same request.")

        # Validate patient existence (reuse existing patient record; never create duplicates)
        from app.models.patient_model import Patient
        patient_stmt = select(Patient).where(Patient.id == data.patient_id, Patient.is_deleted == False)
        if hospital_id is not None:
            patient_stmt = patient_stmt.where(Patient.hospital_id == hospital_id)
        patient_res = await self.db.execute(patient_stmt)
        patient = patient_res.scalar_one_or_none()
        if not patient:
            raise NotFoundException("Patient not found")

        # Validate doctor existence if provided
        if data.doctor_id is not None:
            from app.models.doctor_model import Doctor
            doc_stmt = select(Doctor).where(Doctor.id == data.doctor_id, Doctor.is_deleted == False)
            if hospital_id is not None:
                doc_stmt = doc_stmt.where(Doctor.hospital_id == hospital_id)
            doc_res = await self.db.execute(doc_stmt)
            doc_exists = doc_res.scalar_one_or_none()
            if not doc_exists:
                raise NotFoundException("Doctor not found")

        appointment = None
        if data.appointment_id is not None:
            # Get the appointment and verify basic integrity (patient and doctor match)
            from app.models.appointment_model import Appointment
            appointment_stmt = select(Appointment).where(Appointment.id == data.appointment_id)
            if hospital_id is not None:
                appointment_stmt = appointment_stmt.where(Appointment.hospital_id == hospital_id)
            appointment_result = await self.db.execute(appointment_stmt)
            appointment = appointment_result.scalar_one_or_none()
            if not appointment:
                raise NotFoundException("Appointment not found")

            # 3. It Should be Possible For Doctor/Staff to Only Put Appointment Id of Selected Patient in appointment_id Field.
            if appointment.patient_id != data.patient_id:
                raise BadRequestException("Appointment patient does not match the test order patient")

            if data.doctor_id is not None and appointment.doctor_id != data.doctor_id:
                raise BadRequestException("Appointment doctor does not match the test order doctor")

            # Check future date appointments
            from datetime import date
            if appointment.appointment_date is not None and appointment.appointment_date > date.today():
                raise BadRequestException("Cannot create test order for future date appointments")

            # Check completed appointments only
            from app.core.constants import AppointmentStatus
            is_completed = (
                appointment.appointment_status == AppointmentStatus.COMPLETED
                or appointment.appointment_status == "Checked-Out"
                or appointment.queue_status == "COMPLETED"
                or appointment.check_out_time is not None
            )
            if not is_completed:
                raise BadRequestException("Can only create test order for completed appointments")

        # Resolve doctor profile of logged-in user if available
        from app.models.doctor_model import Doctor
        doc_result = await self.db.execute(
            select(Doctor).where(Doctor.user_id == user_id, Doctor.is_deleted == False)
        )
        doctor = doc_result.scalar_one_or_none()

        # Resolve and validate ALL selected tests before creating any order
        resolved_tests: list[LabTest] = []
        if isinstance(self.test_repo, LabTestRepository):
            fetched_tests = await self.test_repo.get_by_ids(
                requested_test_ids, hospital_id=hospital_id
            )
            tests_by_id = {t.id: t for t in fetched_tests}
        else:
            tests_by_id = {}
            for tid in requested_test_ids:
                t = await self.test_repo.get_by_id(tid, hospital_id=hospital_id)
                if t is not None:
                    tests_by_id[tid] = t
        for tid in requested_test_ids:
            t = tests_by_id.get(tid)
            if not t or not t.is_active:
                raise NotFoundException(f"Lab test with ID {tid} not found or inactive")
            resolved_tests.append(t)

        # Resolve doctor_id to store in all created orders
        resolved_doctor_id = data.doctor_id
        if resolved_doctor_id is None:
            if doctor:
                resolved_doctor_id = doctor.id
            elif appointment:
                resolved_doctor_id = appointment.doctor_id

        seen_department_ids: set[int | None] = set()
        for t in resolved_tests:
            if t.department_id not in seen_department_ids:
                await self._validate_department(t.department_id)
                seen_department_ids.add(t.department_id)

        # Check for existing active/valid orders for this patient across ALL selected lab tests
        if isinstance(self.order_repo, TestOrderRepository):
            existing_orders = await self.order_repo.get_active_orders_by_patient_and_tests(
                patient_id=data.patient_id,
                lab_test_ids=requested_test_ids,
                hospital_id=hospital_id,
            )
        else:
            existing_orders = []
            for tid in requested_test_ids:
                ex = await self.order_repo.get_active_order_by_patient_and_test(
                    patient_id=data.patient_id,
                    lab_test_id=tid,
                    hospital_id=hospital_id,
                )
                if ex is not None:
                    existing_orders.append(ex)
        if existing_orders:
            tests_lookup = {t.id: t for t in resolved_tests}
            conflict_labels = [
                tests_lookup[o.lab_test_id].test_name
                if o.lab_test_id in tests_lookup and tests_lookup[o.lab_test_id].test_name
                else str(o.lab_test_id)
                for o in existing_orders
            ]
            raise BadRequestException(
                f"Lab test order already exists for this patient ({', '.join(conflict_labels)})."
            )

        # Prepare the shared TestOrder fields and create one TestOrder per selected test
        base_order_data = data.model_dump(exclude={"hospital_id", "lab_test_ids"})
        base_order_data["doctor_id"] = resolved_doctor_id

        used_order_numbers: set[str] = set()
        created_orders: list[TestOrder] = []
        test_for_order: list[tuple[TestOrder, LabTest]] = []

        for t in resolved_tests:
            order_number = generate_lab_order_number()
            while order_number in used_order_numbers:
                order_number = generate_lab_order_number()
            used_order_numbers.add(order_number)

            order = TestOrder(
                order_number=order_number,
                ordered_at=utc_now(),
                lab_test_id=t.id,
                department_id=t.department_id,
                created_by=user_id,
                hospital_id=hospital_id,
                **base_order_data,
            )
            order = await self.order_repo.create(order)
            await self.audit_repo.create("create", "lab_order", user_id=user_id, resource_id=str(order.id))
            created_orders.append(order)
            test_for_order.append((order, t))

        primary_order = created_orders[0]
        primary_test = test_for_order[0][1]

        try:
            if primary_order.patient_id:
                from app.models.patient_model import Patient
                patient_obj = await self.db.get(Patient, primary_order.patient_id)
                if patient_obj and patient_obj.user_id:
                    from app.services.notification_service import NotificationService
                    if len(created_orders) == 1:
                        test_name = primary_test.test_name if primary_test and primary_test.test_name else "Lab Test"
                        notif_title = "Lab Order Created"
                        notif_message = f"A new lab order ({primary_order.order_number}) has been placed for {test_name}."
                    else:
                        order_numbers_str = ", ".join(o.order_number for o in created_orders)
                        test_names_str = ", ".join(
                            (t.test_name if t and t.test_name else f"Test #{t.id}")
                            for _, t in test_for_order
                        )
                        notif_title = "Lab Orders Created"
                        notif_message = (
                            f"{len(created_orders)} new lab orders ({order_numbers_str}) "
                            f"have been placed for {test_names_str}."
                        )
                    await NotificationService(self.db).dispatch_notification(
                        user_id=patient_obj.user_id,
                        title=notif_title,
                        message=notif_message,
                        notification_type="PATIENT_LAB_ORDER_CREATED",
                        reference_type="TEST_ORDER",
                        reference_id=primary_order.id,
                        priority="NORMAL",
                    )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch patient lab order notification: %s", notif_exc)

        try:
            is_urgent = str(primary_order.priority or "").strip().lower() in ["urgent", "stat"]
            if is_urgent and primary_order.hospital_id is not None:
                from app.models.role_model import Role
                from app.models.staff_model import Staff
                from app.models.user_model import User
                from app.services.notification_service import NotificationService
                from sqlalchemy import func, or_, select

                tech_role_filter = or_(
                    func.lower(Role.name).in_([
                        "lab technician",
                        "lab_technician",
                        "lab-technician",
                        "labtech",
                        "lab user",
                        "lab_user",
                    ]),
                    func.upper(Role.base_role_type) == "LAB_TECHNICIAN",
                )

                async def _find_techs_for_department(dept_id: int | None, hosp_id: int) -> list[User]:
                    if dept_id is not None:
                        tech_dept_stmt = (
                            select(User)
                            .join(Role, User.role_id == Role.id)
                            .join(Staff, func.lower(Staff.email) == func.lower(User.email))
                            .where(
                                User.hospital_id == hosp_id,
                                User.is_active.is_(True),
                                tech_role_filter,
                                Staff.department_id == dept_id,
                                Staff.hospital_id == hosp_id,
                                Staff.status == 1,
                                Staff.is_deleted.is_(False),
                            )
                        )
                        dept_res = await self.db.execute(tech_dept_stmt)
                        return list(dept_res.scalars().all())

                    tech_stmt = (
                        select(User)
                        .join(Role, User.role_id == Role.id)
                        .join(Staff, func.lower(Staff.email) == func.lower(User.email))
                        .where(
                            User.hospital_id == hosp_id,
                            User.is_active.is_(True),
                            tech_role_filter,
                            Staff.hospital_id == hosp_id,
                            Staff.department_id.is_(None),
                            Staff.status == 1,
                            Staff.is_deleted.is_(False),
                        )
                    )
                    res = await self.db.execute(tech_stmt)
                    found = list(res.scalars().all())
                    if not found:
                        tech_fallback_stmt = (
                            select(User)
                            .join(Role, User.role_id == Role.id)
                            .where(
                                User.hospital_id == hosp_id,
                                User.is_active.is_(True),
                                tech_role_filter,
                            )
                        )
                        fallback_res = await self.db.execute(tech_fallback_stmt)
                        found = list(fallback_res.scalars().all())
                    return found

                techs_by_dept: dict[int | None, list[User]] = {}
                tech_orders_map: dict[int, tuple[User, list[tuple[TestOrder, LabTest]]]] = {}
                for created_ord, created_test in test_for_order:
                    dept_key = created_ord.department_id
                    if dept_key not in techs_by_dept:
                        techs_by_dept[dept_key] = await _find_techs_for_department(
                            dept_key, created_ord.hospital_id
                        )
                    for tech in techs_by_dept[dept_key]:
                        if tech.id not in tech_orders_map:
                            tech_orders_map[tech.id] = (tech, [])
                        tech_orders_map[tech.id][1].append((created_ord, created_test))

                priority_label = (primary_order.priority or "URGENT").strip().upper()
                notif_service = NotificationService(self.db)
                for tech, paired_items in tech_orders_map.values():
                    if len(paired_items) == 1:
                        ord_obj, tst_obj = paired_items[0]
                        t_name = tst_obj.test_name if tst_obj and tst_obj.test_name else "Lab Test"
                        stat_title = f"{priority_label} Lab Order Created"
                        stat_message = (
                            f"{priority_label}: New lab order #{ord_obj.order_number} "
                            f"for {t_name} requires immediate processing."
                        )
                        stat_ref_id = ord_obj.id
                    else:
                        ord_nums = ", ".join(f"#{o.order_number}" for o, _ in paired_items)
                        t_names = ", ".join(
                            (t.test_name if t and t.test_name else f"Test #{t.id}")
                            for _, t in paired_items
                        )
                        stat_title = f"{priority_label} Lab Orders Created"
                        stat_message = (
                            f"{priority_label}: {len(paired_items)} new lab orders ({ord_nums}) "
                            f"for {t_names} require immediate processing."
                        )
                        stat_ref_id = paired_items[0][0].id

                    await notif_service.dispatch_notification(
                        user_id=tech.id,
                        title=stat_title,
                        message=stat_message,
                        notification_type="LAB_ORDER_STAT",
                        reference_type="TEST_ORDER",
                        reference_id=stat_ref_id,
                        priority="HIGH",
                        hospital_id=primary_order.hospital_id,
                    )
        except Exception as stat_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch STAT lab order notification: %s", stat_exc)

        if isinstance(self.order_repo, TestOrderRepository):
            fetched_orders = await self.order_repo.get_by_ids(
                [o.id for o in created_orders], hospital_id=hospital_id
            )
            fetched_map = {o.id: o for o in fetched_orders}
            return [
                self._order_response(fetched_map[o.id])
                for o in created_orders
                if o.id in fetched_map
            ]
        return [await self.get_order(o.id) for o in created_orders]

    async def _resolve_order_list_scope(
        self,
        patient_id: int | None = None,
        current_user = None,
    ) -> tuple[bool, int | list[int] | None, int | None]:
        scoped_patient_id: int | list[int] | None = patient_id
        if current_user:
            role_name = current_user.role.name.lower() if current_user.role else ""
            clean_role = role_name.strip().lower().replace("_", " ")
            if clean_role in ["doctor"]:
                pass
            elif clean_role in ["patient"]:
                from app.services.patient_service import PatientService
                allowed_patient_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
                if not allowed_patient_ids:
                    return False, None, None
                if patient_id is not None:
                    if patient_id not in allowed_patient_ids:
                        return False, None, None
                else:
                    scoped_patient_id = allowed_patient_ids
            elif clean_role in [
                "lab technician", "lab_technician", "lab technician ", "lab user", "lab_user",
                "lab", "lab staff", "lab_staff", "hospital admin", "hospitaladmin", "admin", "superadmin", "super admin"
            ]:
                pass
            elif clean_role in ["nurse"]:
                from app.models.nurse_model import Nurse, NursePatientAssignment
                res = await self.db.execute(select(Nurse).where(Nurse.user_id == current_user.id))
                nurse = res.scalar_one_or_none()
                if not nurse:
                    return False, None, None

                assignment_res = await self.db.execute(
                    select(NursePatientAssignment.patient_id)
                    .where(
                        NursePatientAssignment.nurse_id == nurse.id,
                        NursePatientAssignment.status == "Active"
                    )
                )
                assigned_patient_ids = [row[0] for row in assignment_res.all()]
                if not assigned_patient_ids:
                    return False, None, None

                if patient_id is not None:
                    if patient_id not in assigned_patient_ids:
                        return False, None, None
                else:
                    scoped_patient_id = assigned_patient_ids

        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        return True, scoped_patient_id, hospital_id

    async def list_orders(
        self,
        page: int = 1,
        size: int = 20,
        status: str | None = None,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        current_user=None,
    ):
        skip = (page - 1) * size
        authorized, scoped_patient_id, hospital_id = await self._resolve_order_list_scope(
            patient_id=patient_id, current_user=current_user
        )
        if not authorized:
            return TestOrderListResponse(
                items=[], total=0, page=page, size=size, pages=0, status_counts=TestOrderStatusCounts()
            )

        items = await self.order_repo.list_all(
            skip=skip,
            limit=size,
            status=status,
            patient_id=scoped_patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        total = await self.order_repo.count_all(
            status=status,
            patient_id=scoped_patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        status_counts_dict = await self.order_repo.get_status_counts(
            patient_id=scoped_patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        pages = math.ceil(total / size) if size else 0
        return TestOrderListResponse(
            items=[self._order_response(o) for o in items],
            total=total,
            page=page,
            size=size,
            pages=pages,
            status_counts=TestOrderStatusCounts(**status_counts_dict),
        )

    def _grouped_order_item(self, order: TestOrder) -> PatientGroupedTestOrderItem:
        resp = self._order_response(order)
        return PatientGroupedTestOrderItem(
            test_order_id=resp.id,
            id=resp.id,
            order_number=resp.order_number,
            lab_test_id=resp.lab_test_id,
            test_name=resp.test_name,
            test_code=resp.test_code,
            category=resp.lab_test.category if resp.lab_test else None,
            sample_type=resp.lab_test.sample_type if resp.lab_test else None,
            department_id=resp.department_id,
            department_name=resp.department_name,
            doctor_id=resp.doctor_id,
            doctor_name=resp.doctor_name,
            doctor_code=resp.doctor_code,
            appointment_id=resp.appointment_id,
            status=resp.status,
            priority=resp.priority,
            notes=resp.notes,
            ordered_at=resp.ordered_at,
            completed_at=resp.completed_at,
            created_by=resp.created_by,
            created_by_name=resp.created_by_name,
            created_at=resp.created_at,
            lab_test=resp.lab_test,
        )

    async def list_orders_grouped(
        self,
        page: int = 1,
        size: int = 20,
        status: str | None = None,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        priority: str | None = None,
        search: str | None = None,
        current_user=None,
    ) -> GroupedTestOrderListResponse:
        skip = (page - 1) * size
        authorized, scoped_patient_id, hospital_id = await self._resolve_order_list_scope(
            patient_id=patient_id, current_user=current_user
        )
        if not authorized:
            return GroupedTestOrderListResponse(
                items=[], total=0, page=page, size=size, pages=0, status_counts=TestOrderStatusCounts()
            )

        patient_ids = await self.order_repo.list_grouped_patient_ids(
            skip=skip,
            limit=size,
            status=status,
            patient_id=scoped_patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        orders = await self.order_repo.list_orders_for_patients(
            patient_ids=patient_ids,
            status=status,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        total_patients = await self.order_repo.count_distinct_patients(
            status=status,
            patient_id=scoped_patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )
        status_counts_dict = await self.order_repo.get_status_counts(
            patient_id=scoped_patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            priority=priority,
            search=search,
            hospital_id=hospital_id,
        )

        orders_by_patient: dict[int, list[TestOrder]] = {pid: [] for pid in patient_ids}
        for order in orders:
            orders_by_patient.setdefault(order.patient_id, []).append(order)

        grouped_items: list[PatientLabOrderGroup] = []
        for pid in patient_ids:
            patient_orders = orders_by_patient.get(pid, [])
            if not patient_orders:
                continue
            first_order = patient_orders[0]
            patient_name = None
            patient_code = None
            if first_order.patient:
                p_name = f"{first_order.patient.first_name or ''} {first_order.patient.last_name or ''}".strip()
                patient_name = p_name if p_name else None
                patient_code = first_order.patient.patient_code

            nested_tests: list[PatientGroupedTestOrderItem] = []
            pending_cnt = 0
            in_progress_cnt = 0
            completed_cnt = 0
            approved_cnt = 0
            for ord_obj in patient_orders:
                nested_tests.append(self._grouped_order_item(ord_obj))
                st = (ord_obj.status or "").strip().lower()
                if st in ("ordered", "pending"):
                    pending_cnt += 1
                elif st in ("in_progress", "sample_collected", "technician_verified"):
                    in_progress_cnt += 1
                elif st == "completed":
                    completed_cnt += 1
                elif st == "approved":
                    approved_cnt += 1

            grouped_items.append(
                PatientLabOrderGroup(
                    patient_id=pid,
                    patient_name=patient_name,
                    patient_code=patient_code,
                    total_tests=len(nested_tests),
                    pending_tests=pending_cnt,
                    in_progress_tests=in_progress_cnt,
                    completed_tests=completed_cnt,
                    approved_tests=approved_cnt,
                    latest_ordered_at=max((t.ordered_at for t in nested_tests), default=None),
                    tests=nested_tests,
                )
            )

        pages = math.ceil(total_patients / size) if size else 0
        return GroupedTestOrderListResponse(
            items=grouped_items,
            total=total_patients,
            page=page,
            size=size,
            pages=pages,
            status_counts=TestOrderStatusCounts(**status_counts_dict),
        )

    async def get_order(self, order_id: int, current_user = None) -> TestOrderResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        order = await self.order_repo.get_by_id(order_id, hospital_id=hospital_id)
        if not order:
            raise NotFoundException("Test order not found")
        return self._order_response(order)

    async def update_order(self, order_id: int, data: TestOrderUpdate, user_id: int, current_user = None, hospital_id: int | None = None) -> TestOrderResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        order = await self.order_repo.get_by_id(order_id, hospital_id=target_hospital_id)
        if not order:
            raise NotFoundException("Test order not found")

        if target_hospital_id and getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)

        if data.lab_test_id is not None:
            test = await self.test_repo.get_by_id(data.lab_test_id, hospital_id=target_hospital_id)
            if not test or not test.is_active:
                raise NotFoundException("Lab test not found or inactive")
            order.department_id = test.department_id

        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(order, key, value)

        order = await self.order_repo.update(order)
        await self.audit_repo.create("update", "lab_order", user_id=user_id, resource_id=str(order.id))
        return self._order_response(order)

    async def delete_order(self, order_id: int, current_user, hospital_id: int | None = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        order = await self.order_repo.get_by_id(order_id, hospital_id=target_hospital_id)
        if not order:
            raise NotFoundException("Test order not found")

        # Dynamic Authorization Check
        role_name = current_user.role.name if current_user.role else ""
        is_admin = role_name in UserRole.ADMIN_ROLES

        from app.repositories.rbac_repository import RBACRepository
        rbac_repo = RBACRepository(self.db)
        permissions = await rbac_repo.get_user_permissions(current_user.role_id)
        has_global_delete = "lab:delete" in permissions

        is_creator = order.created_by == current_user.id

        if not (is_admin or has_global_delete or is_creator):
            raise ForbiddenException("You do not have permission to delete this test order")

        await self.order_repo.soft_delete(order)
        await self.audit_repo.create("delete", "lab_order", user_id=current_user.id, resource_id=str(order.id))

    @staticmethod
    def _select_latest_collected_sample(samples: list[Any] | None) -> Any | None:
        """Select the latest collected sample (or latest sample if none is marked collected)."""
        if not samples:
            return None
        collected = [
            s
            for s in samples
            if str(getattr(s, "status", "") or "").strip().lower() == str(SampleStatus.COLLECTED).lower()
            or getattr(s, "collected_at", None) is not None
        ]
        candidates = collected if collected else samples
        return max(
            candidates,
            key=lambda s: (
                getattr(s, "collected_at", None) or getattr(s, "created_at", None) or datetime.min,
                getattr(s, "id", 0) or 0,
            ),
        )

    def _order_response(self, order: TestOrder) -> TestOrderResponse:
        resp = TestOrderResponse.model_validate(order)
        if order.lab_test:
            resp.lab_test = LabTestResponse.model_validate(order.lab_test)
            resp.test_name = order.lab_test.test_name
            resp.test_code = order.lab_test.test_code
        if order.patient:
            p_name = f"{order.patient.first_name or ''} {order.patient.last_name or ''}".strip()
            resp.patient_name = p_name if p_name else None
            resp.patient_code = order.patient.patient_code
        if order.doctor:
            d_name = f"{order.doctor.first_name or ''} {order.doctor.last_name or ''}".strip()
            resp.doctor_name = d_name if d_name else None
            resp.doctor_code = order.doctor.doctor_code
        if order.department:
            resp.department_name = order.department.department_name
        if order.created_by_user:
            c_name = getattr(order.created_by_user, "full_name", None) or f"{getattr(order.created_by_user, 'first_name', '')} {getattr(order.created_by_user, 'last_name', '')}".strip()
            resp.created_by_name = c_name if c_name else order.created_by_user.email

        # Safely read samples without triggering async lazy-load (MissingGreenlet)
        if not hasattr(order, "__table__") or "samples" in order.__dict__:
            raw_samples = getattr(order, "samples", None)
        else:
            raw_samples = None
        latest_sample = self._select_latest_collected_sample(raw_samples)
        if latest_sample is not None:
            resp.collected_at = getattr(latest_sample, "collected_at", None)
            resp.volume = getattr(latest_sample, "volume", None)
            resp.collected_by = getattr(latest_sample, "collected_by", None)
            if not hasattr(latest_sample, "__table__") or "collected_by_user" in latest_sample.__dict__:
                collector = getattr(latest_sample, "collected_by_user", None)
                if collector is not None:
                    collector_name = (
                        getattr(collector, "full_name", None)
                        or f"{getattr(collector, 'first_name', '') or ''} {getattr(collector, 'last_name', '') or ''}".strip()
                    )
                    resp.collected_by_name = collector_name if collector_name else getattr(collector, "email", None)
        return resp

    async def get_pending_tests(self, page: int = 1, size: int = 20,  current_user=None):
        return await self.list_orders(page=page, size=size, status=LabOrderStatus.ORDERED, current_user=current_user)

    async def get_completed_tests(self, page: int = 1, size: int = 20, current_user=None):
        return await self.list_orders(page=page, size=size, status=LabOrderStatus.COMPLETED,  current_user=current_user,)

    # --- Samples ---
    async def collect_sample(self, data: SampleCreate, current_user) -> SampleResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        order = await self.order_repo.get_by_id(data.test_order_id, hospital_id=hospital_id)
        if not order:
            raise NotFoundException("Test order not found")

        # Check if sample already exists for this test order
        if order.status in [LabOrderStatus.COMPLETED, LabOrderStatus.CANCELLED]:
            raise BadRequestException("Cannot collect sample for a completed or cancelled test order")
        existing_sample = await self.sample_repo.get_by_test_order(data.test_order_id, hospital_id=hospital_id)
        if existing_sample:
            raise ConflictException("Sample has already been collected for this test order")

        user_id = current_user.id
        sample_status = data.status or SampleStatus.COLLECTED
        sample = Sample(
            test_order_id=data.test_order_id,
            sample_code=generate_sample_code(),
            sample_type=data.sample_type,
            collected_at=utc_now() if sample_status == SampleStatus.COLLECTED else None,
            collection_date=data.collection_date,
            collected_by=user_id,
            status=sample_status,
            volume=data.volume,
            vial_condition=data.vial_condition,
            notes=data.notes,
        )
        sample = await self.sample_repo.create(sample)
        if sample_status == SampleStatus.COLLECTED:
            order.status = LabOrderStatus.SAMPLE_COLLECTED
            await self.order_repo.update(order)
        await self.audit_repo.create("create", "lab_sample", user_id=user_id, resource_id=str(sample.id))

        if sample_status == SampleStatus.COLLECTED:
            try:
                if order.patient_id:
                    from app.models.patient_model import Patient
                    patient = await self.db.get(Patient, order.patient_id)
                    if patient and not getattr(patient, "is_deleted", False) and patient.user_id:
                        from app.services.notification_service import NotificationService
                        await NotificationService(self.db).dispatch_notification(
                            user_id=patient.user_id,
                            title="Sample Collected",
                            message=f"Your sample for lab order {order.order_number} has been collected.",
                            notification_type="PATIENT_SAMPLE_COLLECTED",
                            reference_type="TEST_ORDER",
                            reference_id=order.id,
                            priority="NORMAL",
                        )
            except Exception as notif_exc:
                import logging
                logging.getLogger(__name__).warning(
                    "Failed to dispatch patient sample collected notification: %s",
                    notif_exc,
                )
        elif sample_status == SampleStatus.REJECTED:
            await self._notify_sample_rejected_safely(sample)

        return SampleResponse.model_validate(sample)

    async def list_samples(self, page: int = 1, size: int = 20, status: str | None = None, current_user=None):
        skip = (page - 1) * size

        normalized_status: str | None = None
        if status is not None:
            clean = status.strip().lower()
            if clean:
                status_map = {
                    "pending": SampleStatus.PENDING,
                    "collect": SampleStatus.PENDING,
                    "pending_collection": SampleStatus.PENDING,
                    "pending collection": SampleStatus.PENDING,
                    "collected": SampleStatus.COLLECTED,
                    "rejected": SampleStatus.REJECTED,
                }
                if clean not in status_map:
                    raise BadRequestException(
                        f"Invalid sample status '{status}'. Allowed values: pending, collect, collected, rejected."
                    )
                normalized_status = status_map[clean]

        department_id = None
        role_name = current_user.role.name.lower() if current_user and current_user.role else ""

        if role_name in ["lab technician", "lab_technician"]:
            pass  # Lab technicians can view all samples in their hospital

        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        items = await self.sample_repo.list_all(
            skip=skip,
            limit=size,
            status=normalized_status,
            department_id=department_id,
            hospital_id=hospital_id,
        )

        total = await self.sample_repo.count_all(
            status=normalized_status,
            department_id=department_id,
            hospital_id=hospital_id,
        )
        return build_paginated_result([SampleResponse.model_validate(s) for s in items], total, page, size)

    async def get_sample(self, sample_id: int, current_user=None) -> SampleResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        sample = await self.sample_repo.get_by_id(sample_id, hospital_id=hospital_id)

        if not sample:
            raise NotFoundException("Sample not found")

        return SampleResponse.model_validate(sample)

    async def update_sample(
        self,
        sample_id: int,
        data: SampleUpdate,
        user_id: int,
        current_user=None,
    ) -> SampleResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        sample = await self.sample_repo.get_by_id(sample_id, hospital_id=hospital_id)

        if not sample:
            raise NotFoundException("Sample not found")

        if sample.collected_at and data.status == SampleStatus.PENDING:
            raise BadRequestException(
                "You cannot change the status of an already collected sample back to pending"
            )

        old_status_norm = str(sample.status or "").strip().lower()
        was_rejected = old_status_norm in ("rejected",)

        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(sample, key, value)

        if sample.status == SampleStatus.COLLECTED and not sample.collected_at:
            sample.collected_at = utc_now()

        sample = await self.sample_repo.update(sample)

        await self.audit_repo.create(
            "update",
            "lab_sample",
            user_id=user_id,
            resource_id=str(sample.id),
        )

        new_status_norm = str(sample.status or "").strip().lower()
        if new_status_norm == "rejected" and not was_rejected:
            await self._notify_sample_rejected_safely(sample)

        return SampleResponse.model_validate(sample)

    async def _notify_sample_rejected_safely(self, sample: Sample):
        try:
            order = getattr(sample, "test_order", None)
            if not order:
                order = await self.order_repo.get_by_id(sample.test_order_id)
            if not order:
                order = await self.db.get(TestOrder, sample.test_order_id)
            if not order or order.hospital_id is None:
                return

            from app.models.doctor_model import Doctor
            from app.models.patient_model import Patient
            from app.models.user_model import User
            from app.models.lab_model import LabTest
            from app.services.notification_service import NotificationService

            notif_service = NotificationService(self.db)

            # Resolve lab test name
            lab_test = getattr(order, "lab_test", None)
            if not lab_test and order.lab_test_id:
                lab_test = await self.db.get(LabTest, order.lab_test_id)
            test_name = lab_test.test_name if lab_test else "Laboratory Test"

            # Resolve patient
            patient = getattr(order, "patient", None)
            if not patient and order.patient_id:
                patient = await self.db.get(Patient, order.patient_id)
            patient_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Patient"

            # 1. Independent Recipient: Attending Doctor
            try:
                if order.doctor_id:
                    doctor = getattr(order, "doctor", None)
                    if not doctor:
                        doctor = await self.db.get(Doctor, order.doctor_id)
                    if doctor and doctor.user_id and doctor.hospital_id == order.hospital_id:
                        doc_user_active = await self.db.scalar(
                            select(User.is_active).where(
                                User.id == doctor.user_id,
                                User.hospital_id == order.hospital_id,
                            )
                        )
                        if doc_user_active:
                            await notif_service.notify_lab_sample_rejected(
                                user_id=doctor.user_id,
                                sample_code=sample.sample_code,
                                order_number=order.order_number,
                                test_name=test_name,
                                recipient_role="DOCTOR",
                                patient_name=patient_name,
                                notes=sample.notes,
                                hospital_id=order.hospital_id,
                                sample_id=sample.id,
                                email=doctor.email,
                                phone=doctor.phone,
                            )
            except Exception as doc_exc:
                import logging
                logging.getLogger(__name__).warning("Failed to notify doctor of sample rejection: %s", doc_exc)

            # 2. Independent Recipient: Patient
            try:
                if patient and patient.user_id and patient.hospital_id == order.hospital_id:
                    pat_user_active = await self.db.scalar(
                        select(User.is_active).where(
                            User.id == patient.user_id,
                            User.hospital_id == order.hospital_id,
                        )
                    )
                    if pat_user_active:
                        await notif_service.notify_lab_sample_rejected(
                            user_id=patient.user_id,
                            sample_code=sample.sample_code,
                            order_number=order.order_number,
                            test_name=test_name,
                            recipient_role="PATIENT",
                            patient_name=patient_name,
                            notes=sample.notes,
                            hospital_id=order.hospital_id,
                            sample_id=sample.id,
                            email=patient.email,
                            phone=patient.phone,
                        )
            except Exception as pat_exc:
                import logging
                logging.getLogger(__name__).warning("Failed to notify patient of sample rejection: %s", pat_exc)

        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch lab sample rejection notification: %s", exc)

    async def delete_sample(
        self,
        sample_id: int,
        user_id: int,
        current_user=None,
    ) -> None:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        sample = await self.sample_repo.get_by_id(sample_id, hospital_id=hospital_id)

        if not sample:
            raise NotFoundException("Sample not found")

        test_order_id = sample.test_order_id

        await self.sample_repo.delete(sample)

        # Check if any active/undeleted samples still remain for the same test_order_id
        from sqlalchemy import select, func
        remaining_count_res = await self.db.execute(
            select(func.count(Sample.id)).where(Sample.test_order_id == test_order_id)
        )
        remaining_count = remaining_count_res.scalar() or 0

        if remaining_count == 0:
            order = await self.order_repo.get_by_id(test_order_id, hospital_id=hospital_id)
            if order:
                order.status = LabOrderStatus.ORDERED
                await self.order_repo.update(order)

        await self.audit_repo.create(
            "delete",
            "lab_sample",
            user_id=user_id,
            resource_id=str(sample.id),
        )

    # --- Results ---
    async def enter_result(
        self,
        data: TestResultCreate,
        current_user,
        document: UploadFile | None = None,
    ) -> TestResultResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        sample = await self.sample_repo.get_by_id(data.sample_id, hospital_id=hospital_id)
        if not sample:
            # Fallback: check if data.sample_id is actually test_order_id with an existing sample
            sample = await self.sample_repo.get_by_test_order(data.sample_id, hospital_id=hospital_id)

        order = None
        if sample:
            order = await self.order_repo.get_by_id(sample.test_order_id, hospital_id=hospital_id)
        else:
            # Fallback: check if data.sample_id is a test_order_id needing a sample
            order = await self.order_repo.get_by_id(data.sample_id, hospital_id=hospital_id)
            if order:
                if order.status in [LabOrderStatus.COMPLETED, LabOrderStatus.CANCELLED]:
                    raise BadRequestException("Cannot enter result for a completed or cancelled test order")
                sample_type = "blood"
                if order.lab_test_id:
                    lab_test = await self.test_repo.get_by_id(order.lab_test_id)
                    if lab_test and lab_test.sample_type:
                        sample_type = lab_test.sample_type
                sample = Sample(
                    test_order_id=order.id,
                    sample_code=generate_sample_code(),
                    sample_type=sample_type,
                    collected_at=utc_now(),
                    collected_by=current_user.id,
                    status=SampleStatus.COLLECTED,
                    volume="Standard",
                    notes="Auto-collected during result entry",
                )
                sample = await self.sample_repo.create(sample)
                order.status = LabOrderStatus.SAMPLE_COLLECTED
                await self.order_repo.update(order)

        if not sample:
            raise NotFoundException("Sample not found")

        if not order:
            raise NotFoundException("Test order not found")

        if sample.status != SampleStatus.COLLECTED or not sample.collected_at:
            sample.status = SampleStatus.COLLECTED
            if not sample.collected_at:
                sample.collected_at = utc_now()
            await self.sample_repo.update(sample)

        if order.status in [LabOrderStatus.COMPLETED, LabOrderStatus.CANCELLED]:
            raise BadRequestException("Cannot enter result for a completed or cancelled test order")

        existing_result = await self.result_repo.get_by_test_order(sample.test_order_id, hospital_id=hospital_id)
        if existing_result:
            raise BadRequestException("Test result already exists for this test order.")

        document_url = None

        if document:
            from app.utils.file_upload import save_upload
            document_url = await save_upload(document, "lab_results")

        dump_data = data.model_dump()
        dump_data.pop("sample_id", None)
        dump_data["test_order_id"] = sample.test_order_id

        result = TestResult(
            entered_by=current_user.id,
            entered_at=utc_now(),
            status="completed",
            document_url=document_url,
            **dump_data,
        )

        result = await self.result_repo.create(result)

        order.status = LabOrderStatus.IN_PROGRESS
        await self.order_repo.update(order)

        await self.audit_repo.create(
            "create",
            "lab_result",
            user_id=current_user.id,
            resource_id=str(result.id),
        )

        try:
            await NotificationService(self.db).create_critical_value_alert(result, order)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to send critical value alert: {e}")

        return TestResultResponse.model_validate(result)

    async def list_results(
        self, page: int = 1, size: int = 20, test_order_id: int | None = None, is_critical: bool | None = None, current_user=None):
        skip = (page - 1) * size
        department_id = None
        role_name = current_user.role.name.lower() if current_user and current_user.role else ""

        if role_name in ["lab technician", "lab_technician"]:
            pass  # Lab technicians can view all results in their hospital

        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        items = await self.result_repo.list_all(
            skip=skip,
            limit=size,
            test_order_id=test_order_id,
            is_critical=is_critical,
            department_id=department_id,
            hospital_id=hospital_id,
        )
        total = await self.result_repo.count_all(
            test_order_id=test_order_id,
            is_critical=is_critical,
            department_id=department_id,
            hospital_id=hospital_id,
        )
        return build_paginated_result([TestResultResponse.model_validate(r) for r in items], total, page, size)

    async def get_result(self, result_id: int, current_user=None) -> TestResultResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        result = await self.result_repo.get_by_id(result_id, hospital_id=hospital_id)

        if not result:
            raise NotFoundException("Test result not found")

        return TestResultResponse.model_validate(result)


    async def update_result(
        self,
        result_id: int,
        data,
        user_id: int,
        document=None,
        current_user=None,
    ) -> TestResultResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        result = await self.result_repo.get_by_id(result_id, hospital_id=hospital_id)

        if not result:
            raise NotFoundException("Test result not found")

        if document:
            from app.utils.file_upload import save_upload
            result.document_url = await save_upload(document, "lab_results")

        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(result, key, value)

        result = await self.result_repo.update(result)

        await self.audit_repo.create(
            "update",
            "lab_result",
            user_id=user_id,
            resource_id=str(result.id),
        )

        try:
            order = await self.order_repo.get_by_id(result.test_order_id, hospital_id=hospital_id)
            if order:
                await NotificationService(self.db).create_critical_value_alert(result, order)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to send critical value alert on update: {e}")

        return TestResultResponse.model_validate(result)

    async def get_critical_alerts(self, current_user) -> list[CriticalAlert]:
        department_id = None
        role_name = current_user.role.name.lower() if current_user and current_user.role else ""

        if role_name in ["lab technician", "lab_technician"]:
            pass  # Lab technicians can view all critical alerts in their hospital

        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        results = await self.result_repo.get_critical_alerts(
            current_user_id=current_user.id,
            department_id=department_id,
            hospital_id=hospital_id,
        )

        alerts = []
        for r in results:
            order = await self.order_repo.get_by_id(r.test_order_id, hospital_id=hospital_id)
            alerts.append(CriticalAlert(
                result_id=r.id,
                test_order_id=r.test_order_id,
                order_number=order.order_number if order else "",
                patient_id=order.patient_id if order else 0,
                parameter_name=r.parameter_name,
                result_value=r.result_value,
                entered_at=r.entered_at,
            ))
        return alerts

    # --- Reports ---
    async def _generate_report_pdf(
        self,
        report: LabReport,
        order,
        *,
        is_download_pdf: bool = False,
    ) -> str:
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.models.hospital_model import Hospital
        from sqlalchemy import select

        patient = await self.db.get(Patient, order.patient_id)
        doctor = await self.db.get(Doctor, order.doctor_id) if order.doctor_id else None

        effective_hosp_id = getattr(order, "hospital_id", None) or getattr(report, "hospital_id", None)
        hospital = await self.db.get(Hospital, effective_hosp_id) if effective_hosp_id else None

        result_objs = await self.db.execute(select(TestResult).where(TestResult.test_order_id == order.id))
        results = list(result_objs.scalars().all())

        columns = ["Parameter", "Result Value", "Unit", "Normal Range", "Is Critical"]
        rows = [
            [
                r.parameter_name,
                r.result_value,
                r.unit or "-",
                r.normal_range or "-",
                "Yes" if r.is_critical else "No"
            ]
            for r in results
        ]

        if report.approved_at:
            generated_at_str = format_datetime_ist_12h(report.approved_at, assume_utc_if_naive=True)
        elif report.generated_at:
            generated_at_str = format_datetime_ist_12h(report.generated_at, assume_utc_if_naive=True)
        else:
            generated_at_str = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)

        # Hospital branding (Multi-tenant isolated via centralized BrandingResolverService)
        effective_hosp_id = getattr(order, "hospital_id", None) or (patient.hospital_id if patient else None)
        from app.services.branding_resolver_service import BrandingResolverService
        branding = await BrandingResolverService.resolve_branding(self.db, hospital_id=effective_hosp_id)
        hospital_name = branding.hospital_name
        hospital_address = branding.hospital_address
        hospital_phone = branding.hospital_phone
        hospital_email = branding.hospital_email
        hospital_website = branding.hospital_website
        pdf_logo_src = branding.logo_data_uri

        doc_display_name = ""
        if doctor:
            raw_doc_name = f"{doctor.first_name or ''} {doctor.last_name or ''}".strip()
            if raw_doc_name.lower().startswith("dr.") or raw_doc_name.lower().startswith("dr "):
                doc_display_name = raw_doc_name
            else:
                doc_display_name = f"Dr. {raw_doc_name}" if raw_doc_name else ""

        report_data = {
            "title": "Diagnostic Report",
            "hospital_name": hospital_name or (hospital.name if hospital else "NexaCare Healthcare"),
            "hospital_address": hospital_address,
            "hospital_phone": hospital_phone,
            "hospital_email": hospital_email,
            "hospital_website": hospital_website,
            "hospital_logo": pdf_logo_src,
            "is_nabh_accredited": branding.is_nabh_accredited,
            "accreditation_logo_data_uri": branding.accreditation_logo_data_uri,
            "order_number": order.order_number,
            "report_number": report.report_number,
            "status": report.status,
            "generated_at": generated_at_str,
            "downloaded_at": format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
            "patient_name": f"{patient.first_name} {patient.last_name}" if patient else "Unknown",
            "patient_code": patient.patient_code if patient else "Unknown",
            "patient_gender": patient.gender if patient else "Unknown",
            "patient_dob": str(patient.dob) if patient and patient.dob else "Unknown",
            "doctor_name": doc_display_name,
            "doctor_code": doctor.doctor_code if doctor else "",
            "doctor_specialization": (getattr(doctor, "specialization", None) or "").strip() if doctor else "",
            "doctor_qualification": (getattr(doctor, "qualification", None) or "").strip() if doctor else "",
            "doctor_license": (getattr(doctor, "license_number", None) or "").strip() if doctor else "",
            "test_name": order.lab_test.test_name if order.lab_test else "Unknown",
            "test_category": order.lab_test.category if order.lab_test else "Unknown",
            "sample_type": order.lab_test.sample_type if order.lab_test else "Blood",
            "summary": report.summary or report.remarks or "",
            "columns": columns,
            "rows": rows,
            "is_download_pdf": is_download_pdf,
        }

        path = await generate_lab_report_html(
            report.report_number,
            report_data,
            file_suffix="_download" if is_download_pdf else "",
        )
        return path

    async def create_report(self, data: LabReportCreate, current_user) -> LabReportResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        result = None
        order = None

        if data.test_result_id is not None and data.test_order_id is not None:
            result = await self.result_repo.get_by_id(data.test_result_id, hospital_id=hospital_id)
            if not result:
                raise NotFoundException("Test result not found")
            if result.test_order_id != data.test_order_id:
                raise BadRequestException("test_result_id does not belong to the specified test_order_id")
            order = await self.order_repo.get_by_id(data.test_order_id, hospital_id=hospital_id)
        elif data.test_result_id is not None:
            result = await self.result_repo.get_by_id(data.test_result_id, hospital_id=hospital_id)
            if not result:
                raise NotFoundException("Test result not found")
            order = await self.order_repo.get_by_id(result.test_order_id, hospital_id=hospital_id)
        elif data.test_order_id is not None:
            order = await self.order_repo.get_by_id(data.test_order_id, hospital_id=hospital_id)
            if order:
                result = await self.result_repo.get_by_test_order(order.id, hospital_id=hospital_id)
        else:
            raise BadRequestException("Either test_order_id or test_result_id must be provided")

        if not order:
            order_id_to_check = data.test_order_id or (result.test_order_id if result else None)
            from sqlalchemy import text
            raw_order = await self.db.execute(
                text("SELECT id, order_number, is_deleted, deleted_at FROM test_orders WHERE id = :order_id"),
                {"order_id": order_id_to_check}
            )
            row = raw_order.fetchone()
            if row:
                raise NotFoundException(
                    f"Test order not found (Raw order exists in DB with is_deleted={row.is_deleted}, deleted_at={row.deleted_at})"
                )
            else:
                raise NotFoundException(
                    f"Test order not found (No record exists in test_orders table with ID={order_id_to_check})"
                )

        if order.status == LabOrderStatus.CANCELLED:
            raise BadRequestException("Cannot create lab report for a cancelled test order")

        sample = await self.sample_repo.get_by_test_order(order.id, hospital_id=hospital_id)

        if not sample or sample.status != SampleStatus.COLLECTED:
            raise BadRequestException(
                "Cannot create lab report before collecting sample"
            )

        if not result:
            result = await self.result_repo.get_by_test_order(order.id, hospital_id=hospital_id)
        if not result:
            raise BadRequestException(
                "Cannot create lab report before entering test results. Please enter test results first."
            )

        # Duplicate active report prevention
        existing_report_res = await self.db.execute(
            select(LabReport).where(
                LabReport.test_order_id == order.id,
                LabReport.status != LabReportStatus.REJECTED,
            )
        )
        existing_report = existing_report_res.scalar_one_or_none()
        if existing_report:
            raise BadRequestException(
                f"Lab report already exists for this test order (Report #{existing_report.report_number})"
            )

        remarks = getattr(data, "remarks", None) or data.summary or (result.remark if result else None)
        summary = data.summary or (result.remark if result else None)

        report = LabReport(
            test_order_id=order.id,
            report_number=generate_lab_report_number(),
            summary=summary,
            remarks=remarks,
            status=LabReportStatus.DRAFT,
            generated_at=utc_now(),
            generated_by=current_user.id,
            approved_by=None,
            approved_at=None,
        )

        try:
            report.report_path = await self._generate_report_pdf(report, order)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to generate report PDF during create_report: {e}")

        report = await self.report_repo.create(report)
        await self.audit_repo.create("create", "lab_report", user_id=current_user.id, resource_id=str(report.id))

        await self._notify_report_technicians_safe(
            report=report,
            hospital_id=hospital_id or getattr(order, "hospital_id", None),
            title="Lab Report Created",
            message=f"Lab report {report.report_number} has been created (Draft) and is ready for technician verification.",
            notification_type="LAB_REPORT_CREATED",
            priority="NORMAL",
            include_report_actors=False,
        )

        return LabReportResponse.model_validate(report)

    async def list_reports(
        self,
        page: int = 1,
        size: int = 20,
        status: str | None = None,
        current_user=None,
    ):
        skip = (page - 1) * size

        department_id = None
        generated_by = None
        doctor_id = None
        role_name = current_user.role.name.lower() if current_user and current_user.role else ""

        if role_name in ["lab technician", "lab_technician"]:
            pass  # Lab technicians can view all lab reports in the hospital
        elif role_name == "doctor":
            pass
        elif role_name == "pharmacist" or role_name in [r.lower() for r in UserRole.ADMIN_ROLES]:
            # Pharmacists and Admins can view all lab reports (no filter applied)
            pass
        else:
            generated_by = current_user.id

        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        items = await self.report_repo.list_all(
            skip=skip,
            limit=size,
            status=status,
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )

        total = await self.report_repo.count_all(
            status=status,
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )

        # Dashboard card counts for Lab Reports page
        total_reports_count = await self.report_repo.count_all(
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )
        approved_count = await self.report_repo.count_all(
            status="approved",
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )
        rejected_count = await self.report_repo.count_all(
            status="rejected",
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )
        draft_count = await self.report_repo.count_all(
            status="draft",
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )
        tech_verified_count = await self.report_repo.count_all(
            status="technician_verified",
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )
        pending_approval_count = await self.report_repo.count_all(
            status="pending_approval",
            department_id=department_id,
            generated_by=generated_by,
            doctor_id=doctor_id,
            hospital_id=hospital_id,
        )
        pending_review_count = draft_count + tech_verified_count + pending_approval_count
        critical_rejected_count = rejected_count

        import math
        from app.schemas.lab_schema import LabReportListWithCountsResponse

        pages = math.ceil(total / size) if size else 0
        return LabReportListWithCountsResponse(
            items=[LabReportResponse.model_validate(r) for r in items],
            total=total,
            page=page,
            size=size,
            pages=pages,
            pending_review_count=pending_review_count,
            approved_count=approved_count,
            critical_rejected_count=critical_rejected_count,
            total_reports_count=total_reports_count,
            pending_review=pending_review_count,
            approved=approved_count,
            critical_rejected=critical_rejected_count,
            total_reports=total_reports_count,
        )

    async def get_report(self, report_id: int, current_user) -> LabReportResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        report = await self.report_repo.get_by_id(report_id, hospital_id=hospital_id)

        if not report:
           raise NotFoundException("Lab report not found")

        await self._validate_lab_report_access(report, current_user, "read", hospital_id=hospital_id)

        return LabReportResponse.model_validate(report)

    async def _validate_lab_report_access(
        self,
        report: LabReport,
        current_user,
        action: str,
        hospital_id: int | None = None,
    ) -> None:
        role_name = (
            current_user.role.name.lower()
            if current_user and current_user.role
            else ""
        )

        if role_name not in ["lab technician", "lab_technician"]:
            return

        order = await self.order_repo.get_by_id(report.test_order_id, hospital_id=hospital_id)

        if not order:
            raise NotFoundException("Test order not found")

    async def verify_by_technician(
        self,
        report_id: int,
        data: LabReportTechnicianVerifyRequest,
        current_user,
    ) -> LabReportResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        report = await self.report_repo.get_by_id(report_id, hospital_id=hospital_id)
        if not report:
            raise NotFoundException("Lab report not found")

        role_name = current_user.role.name.lower() if current_user and current_user.role else ""
        is_admin = role_name in [r.lower() for r in UserRole.ADMIN_ROLES]
        if not is_admin and role_name not in ["lab technician", "lab_technician"]:
            raise ForbiddenException("Only lab technicians can perform technician verification.")

        if report.status == LabReportStatus.APPROVED:
            raise BadRequestException("Report already approved")
        if report.status == LabReportStatus.TECHNICIAN_VERIFIED:
            raise BadRequestException("Report has already been verified by a technician")
        if report.status == LabReportStatus.REJECTED:
            raise BadRequestException("Cannot verify a rejected report")

        await self._validate_lab_report_access(
            report,
            current_user,
            "verify as technician",
            hospital_id=hospital_id,
        )

        order = await self.order_repo.get_by_id(report.test_order_id, hospital_id=hospital_id)
        if not order:
            raise NotFoundException("Test order not found")

        # Verify that test results exist before technician can verify
        results_count = await self.result_repo.count_all(test_order_id=order.id, hospital_id=hospital_id)
        if results_count == 0:
            raise BadRequestException("Cannot verify lab report before test results are entered.")

        report.status = LabReportStatus.TECHNICIAN_VERIFIED
        report.technician_verified_by = current_user.id
        report.technician_verified_at = utc_now()
        if data.technician_remarks:
            report.technician_remarks = data.technician_remarks
            if not report.summary:
                report.summary = data.technician_remarks

        order.status = LabOrderStatus.TECHNICIAN_VERIFIED
        await self.order_repo.update(order)

        report = await self.report_repo.update(report)
        await self.audit_repo.create(
            "technician_verify",
            "lab_report",
            user_id=current_user.id,
            resource_id=str(report.id),
        )

        # Notify doctor that technician verification is complete
        try:
            if order.doctor_id:
                from app.models.doctor_model import Doctor
                doctor = await self.db.get(Doctor, order.doctor_id)
                if doctor and doctor.user_id:
                    await NotificationService(self.db).dispatch_notification(
                        user_id=doctor.user_id,
                        title="Lab Report Awaiting Doctor Verification",
                        message=f"Lab report {report.report_number} has been verified by technician and is awaiting your final verification.",
                        notification_type="LAB_REPORT_TECHNICIAN_VERIFIED",
                        reference_type="LAB_REPORT",
                        reference_id=report.id,
                        priority="NORMAL",
                        email=None,
                        phone=None,
                    )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch doctor notification on technician verification: %s", exc)

        await self._notify_report_technicians_safe(
            report=report,
            hospital_id=hospital_id or getattr(order, "hospital_id", None),
            title="Lab Report Technician Verified",
            message=f"Lab report {report.report_number} has been verified by technician and sent for doctor approval.",
            notification_type="LAB_REPORT_TECHNICIAN_VERIFIED",
            priority="NORMAL",
            include_report_actors=True,
        )

        return LabReportResponse.model_validate(report)

    async def verify_by_doctor(
        self,
        report_id: int,
        data: LabReportDoctorVerifyRequest,
        current_user,
    ) -> LabReportResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        role_name = current_user.role.name.lower() if current_user and current_user.role else ""
        is_admin = role_name in [r.lower() for r in UserRole.ADMIN_ROLES]
        if not is_admin and role_name != "doctor":
            raise ForbiddenException("Only doctors or pathologists can perform doctor verification.")

        report = await self.report_repo.get_by_id(report_id, hospital_id=hospital_id)
        if not report:
            raise NotFoundException("Lab report not found")

        if report.status == LabReportStatus.APPROVED:
            raise BadRequestException("Report already approved")
        if report.status == LabReportStatus.REJECTED:
            raise BadRequestException("Cannot verify a rejected report")

        # Strict sequential validation: Technician verification is prerequisite
        if report.status != LabReportStatus.TECHNICIAN_VERIFIED:
            raise BadRequestException("Report must be verified by Lab Technician first before Doctor verification.")

        if data.approved:
            report.status = LabReportStatus.APPROVED
            report.doctor_verified_by = current_user.id
            report.doctor_verified_at = utc_now()
            report.approved_by = current_user.id
            report.approved_at = utc_now()
            if data.doctor_remarks:
                report.doctor_remarks = data.doctor_remarks
                report.summary = data.doctor_remarks
                report.remarks = data.doctor_remarks

            order = await self.order_repo.get_by_id(report.test_order_id, hospital_id=hospital_id)
            if order:
                order.status = LabOrderStatus.COMPLETED
                order.completed_at = utc_now()
                await self.order_repo.update(order)

            try:
                report.report_path = await self._generate_report_pdf(report, order)
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"Failed to regenerate report PDF during verify_by_doctor: {e}")

            try:
                from app.models.patient_model import Patient
                from app.models.doctor_model import Doctor
                patient = await self.db.get(Patient, order.patient_id)
                doctor = await self.db.get(Doctor, order.doctor_id) if order.doctor_id else None

                notif_service = NotificationService(self.db)
                test_name = order.lab_test.test_name if order.lab_test else "Lab Test"

                # Notify Patient
                if patient and patient.user_id:
                    await notif_service.dispatch_notification(
                        user_id=patient.user_id,
                        title="Lab Report Approved",
                        message=f"Your lab report {report.report_number} for {test_name} has been approved and is now available.",
                        notification_type="LAB_REPORT_APPROVED",
                        reference_type="LAB_REPORT",
                        reference_id=report.id,
                        priority="NORMAL",
                        email=patient.email,
                        phone=patient.phone,
                    )

                # Notify Doctor
                if doctor and doctor.user_id:
                    patient_name = f"{patient.first_name} {patient.last_name}" if patient else "Patient"
                    await notif_service.dispatch_notification(
                        user_id=doctor.user_id,
                        title="Lab Report Approved",
                        message=f"Lab report {report.report_number} for {patient_name} has been approved.",
                        notification_type="LAB_REPORT_APPROVED",
                        reference_type="LAB_REPORT",
                        reference_id=report.id,
                        priority="NORMAL",
                        email=None,
                        phone=None,
                    )
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("Failed to dispatch lab report approval notification: %s", exc)

            await self._notify_report_technicians_safe(
                report=report,
                hospital_id=hospital_id or (getattr(order, "hospital_id", None) if order else None),
                title="Lab Report Approved",
                message=f"Lab report {report.report_number} has been approved by doctor.",
                notification_type="LAB_REPORT_APPROVED",
                priority="NORMAL",
                include_report_actors=True,
            )
        else:
            report.status = LabReportStatus.REJECTED
            report.doctor_remarks = data.doctor_remarks
            report.remarks = data.doctor_remarks

        report = await self.report_repo.update(report)
        await self.audit_repo.create(
            "doctor_verify",
            "lab_report",
            user_id=current_user.id,
            resource_id=str(report.id),
        )

        if not data.approved:
            report_num = report.report_number or f"#{report.id}"
            remark_text = data.doctor_remarks or "No specific remarks provided."
            reject_hid = hospital_id
            if reject_hid is None and getattr(report, "test_order_id", None):
                order_for_hid = await self.order_repo.get_by_id(report.test_order_id)
                reject_hid = getattr(order_for_hid, "hospital_id", None) if order_for_hid else None
            await self._notify_report_technicians_safe(
                report=report,
                hospital_id=reject_hid,
                title="Lab Report Rejected by Doctor",
                message=f"Lab report {report_num} was rejected by doctor. Remarks: {remark_text}",
                notification_type="LAB_REPORT_REJECTED",
                priority="HIGH",
                include_report_actors=True,
            )

        return LabReportResponse.model_validate(report)

    async def approve_report(self, report_id: int, data: LabReportApprove, current_user) -> LabReportResponse:
        return await self.verify_by_doctor(
            report_id=report_id,
            data=LabReportDoctorVerifyRequest(doctor_remarks=data.remarks, approved=data.approved),
            current_user=current_user,
        )


    async def reject_lab_report(
        self,
        report_id: int,
        data: RejectLabReportRequest,
        user_id: int,
        current_user=None,
    ) -> LabReportResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        report = await self.report_repo.get_by_id(report_id, hospital_id=hospital_id)
        if not report:
            raise NotFoundException("Lab report not found")

        from app.core.constants import LabReportStatus
        if report.status == LabReportStatus.APPROVED:
            raise BadRequestException("Already approved report cannot be rejected")
        if report.status == LabReportStatus.REJECTED:
            raise BadRequestException("Report is already rejected")

        report = await self.report_repo.reject_report(
            report_id=report_id,
            remarks=data.remarks,
            rejected_by=user_id,
            hospital_id=hospital_id,
        )

        await self.audit_repo.create(
            action="REPORT_REJECTED",
            resource="lab_report",
            user_id=user_id,
            resource_id=str(report.id),
            details=data.remarks
        )

        if report:
            report_num = report.report_number or f"#{report.id}"
            remark_text = data.remarks or "No specific remarks provided."
            reject_hid = hospital_id
            if reject_hid is None and getattr(report, "test_order_id", None):
                order_for_hid = await self.order_repo.get_by_id(report.test_order_id)
                reject_hid = getattr(order_for_hid, "hospital_id", None) if order_for_hid else None
            await self._notify_report_technicians_safe(
                report=report,
                hospital_id=reject_hid,
                title="Lab Report Rejected by Doctor",
                message=f"Lab report {report_num} was rejected by doctor. Remarks: {remark_text}",
                notification_type="LAB_REPORT_REJECTED",
                priority="HIGH",
                include_report_actors=True,
            )

        return LabReportResponse.model_validate(report)

    async def delete_report(self, report_id: int, current_user) -> None:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        report = await self.report_repo.get_by_id(report_id, hospital_id=hospital_id)
        if not report:
            raise NotFoundException("Lab report not found")

        await self._validate_lab_report_access(report, current_user, "delete", hospital_id=hospital_id)

        await self.report_repo.delete(report)
        await self.audit_repo.create("delete", "lab_report", user_id=current_user.id, resource_id=str(report_id))

    @staticmethod
    def _resolve_report_disk_path(path_str: str | None) -> str | None:
        if not path_str:
            return None
        p = path_str.replace("\\", "/")
        if p.startswith("/"):
            p = p.lstrip("/")
        if p.startswith("uploads/"):
            return os.path.join("app", p)
        return p

    @staticmethod
    def _report_pdf_needs_regeneration(report: LabReport, candidate_path: str | None) -> bool:
        if not candidate_path or not (report.report_path or "").lower().endswith(".pdf"):
            return True
        if not os.path.isfile(candidate_path) or os.path.getsize(candidate_path) < 5:
            return True
        try:
            with open(candidate_path, "rb") as f:
                if f.read(5) != b"%PDF-":
                    return True
        except OSError:
            return True
        pdf_mtime = os.path.getmtime(candidate_path)
        template_path = os.path.join("app", "templates", "report_template.html")
        if os.path.isfile(template_path) and os.path.getmtime(template_path) > pdf_mtime:
            return True
        updated_at = getattr(report, "updated_at", None)
        if isinstance(updated_at, datetime):
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            if updated_at.timestamp() > pdf_mtime:
                return True
        return False

    async def ensure_report_pdf(
        self,
        report_id: int,
        current_user,
        *,
        action: str = "download",
        allow_rejected: bool = True,
    ) -> tuple[LabReport, TestOrder, str, int | None]:
        """Validate access, regenerate the lab report PDF if missing/stale, and return (report, order, disk_path, hospital_id)."""
        from app.core.dependencies import resolve_tenant_id

        hospital_id = resolve_tenant_id(current_user)
        report = await self.report_repo.get_by_id(report_id, hospital_id=hospital_id)
        if not report:
            raise NotFoundException("Report file not found")

        await self._validate_lab_report_access(
            report,
            current_user,
            action,
            hospital_id=hospital_id,
        )

        if not allow_rejected and report.status == LabReportStatus.REJECTED:
            raise BadRequestException("Cannot send a rejected lab report via email.")

        order = await self.order_repo.get_by_id(report.test_order_id, hospital_id=hospital_id)
        if not order:
            raise NotFoundException("Associated test order not found")

        if action == "download":
            lock = _LAB_REPORT_GEN_LOCKS.setdefault(f"{report_id}:download", asyncio.Lock())
            async with lock:
                path = await self._generate_report_pdf(report, order, is_download_pdf=True)
                disk_path = self._resolve_report_disk_path(path)
        else:
            disk_path = self._resolve_report_disk_path(report.report_path)
            if self._report_pdf_needs_regeneration(report, disk_path):
                lock = _LAB_REPORT_GEN_LOCKS.setdefault(report_id, asyncio.Lock())
                async with lock:
                    disk_path = self._resolve_report_disk_path(report.report_path)
                    if self._report_pdf_needs_regeneration(report, disk_path):
                        path = await self._generate_report_pdf(report, order)
                        report.report_path = path
                        await self.report_repo.update(report)
                        disk_path = self._resolve_report_disk_path(report.report_path)

        if not disk_path or not os.path.exists(disk_path):
            raise NotFoundException("Report PDF file not found")

        return report, order, disk_path, hospital_id

    async def send_report_email(
        self,
        report_id: int,
        data: LabReportSendEmailRequest | None,
        current_user,
    ) -> LabReportSendEmailResponse:
        """Ensure the lab report PDF is generated and send it as an email attachment to the patient or provided email."""
        from app.models.patient_model import Patient
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.email_sender import send_email

        report, order, disk_path, hospital_id = await self.ensure_report_pdf(
            report_id,
            current_user,
            action="email",
            allow_rejected=False,
        )

        patient = await self.db.get(Patient, order.patient_id)
        if not patient:
            raise NotFoundException("Associated patient record not found")

        explicit_email = str(data.email).strip() if data and data.email else None
        patient_email = patient.email.strip() if patient.email else None
        recipient_email = explicit_email or patient_email
        if not recipient_email:
            raise BadRequestException(
                "No email address available for the patient. Please provide an email address."
            )

        effective_hosp_id = hospital_id or getattr(order, "hospital_id", None) or getattr(patient, "hospital_id", None)
        branding = await BrandingResolverService.resolve_branding(self.db, hospital_id=effective_hosp_id)
        hospital_name = branding.hospital_name or "NexaCare Healthcare"

        patient_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip() or "Patient"
        test_name = order.lab_test.test_name if getattr(order, "lab_test", None) else "Diagnostic Test"
        custom_subject = data.subject if data and data.subject else None
        custom_message = data.message if data and data.message else None

        subject = custom_subject or f"Lab Report #{report.report_number} - {test_name}"
        summary_text = report.summary or report.remarks or "Please find your attached lab report PDF."

        note_html = (
            f"<p><strong>Note:</strong> {html.escape(custom_message)}</p>"
            if custom_message
            else ""
        )
        html_body = (
            f"<h3>Diagnostic Lab Report</h3>"
            f"<p>Dear {html.escape(patient_name)},</p>"
            f"<p>Please find attached your lab report <strong>#{html.escape(report.report_number)}</strong> "
            f"for <strong>{html.escape(test_name)}</strong> (Order #{html.escape(order.order_number)}).</p>"
            f"<ul>"
            f"<li><strong>Patient ID:</strong> {html.escape(patient.patient_code or '-')}</li>"
            f"<li><strong>Summary / Remarks:</strong> {html.escape(summary_text)}</li>"
            f"</ul>"
            f"{note_html}"
            f"<p>Regards,<br/><strong>{html.escape(hospital_name)}</strong></p>"
        )
        plain_parts = [
            f"Dear {patient_name},",
            f"Please find attached your lab report #{report.report_number} for {test_name} (Order #{order.order_number}).",
            f"Patient ID: {patient.patient_code or '-'}",
            f"Summary / Remarks: {summary_text}",
        ]
        if custom_message:
            plain_parts.append(f"Note: {custom_message}")
        plain_parts.append(f"Regards,\n{hospital_name}")
        plain_body = "\n\n".join(plain_parts)

        sent = await send_email(
            to=recipient_email,
            subject=subject,
            body=html_body,
            plain_body=plain_body,
            attachment_path=disk_path,
        )
        if not sent:
            await self.record_report_share_log(
                report_id=report.id,
                patient_id=patient.id,
                hospital_id=effective_hosp_id,
                sharing_method="Email",
                recipient_details=recipient_email,
                shared_by=current_user.id,
                delivery_status="Failed",
                failure_reason="SMTP server rejected or could not deliver the email",
            )
            await self.db.commit()
            raise BadRequestException("Failed to send lab report email. Please check SMTP configuration.")

        await self.record_report_share_log(
            report_id=report.id,
            patient_id=patient.id,
            hospital_id=effective_hosp_id,
            sharing_method="Email",
            recipient_details=recipient_email,
            shared_by=current_user.id,
            delivery_status="Sent",
        )

        await self.audit_repo.create(
            action="REPORT_EMAILED",
            resource="lab_report",
            user_id=current_user.id,
            resource_id=str(report.id),
            details=f"Sent lab report {report.report_number} to {recipient_email}",
        )

        return LabReportSendEmailResponse(
            report_id=report.id,
            report_number=report.report_number,
            recipient_email=recipient_email,
            attachment_filename=os.path.basename(disk_path),
            report_path=report.report_path or disk_path,
            sent=True,
        )

    async def record_report_share_log(
        self,
        *,
        report_id: int,
        patient_id: int,
        hospital_id: int | None,
        sharing_method: str,
        recipient_details: str,
        shared_by: int | None,
        delivery_status: str,
        failure_reason: str | None = None,
    ) -> LabReportShareLog:
        """Persist a lab report sharing history record."""
        entry = LabReportShareLog(
            hospital_id=hospital_id,
            report_id=report_id,
            patient_id=patient_id,
            sharing_method=sharing_method,
            recipient_details=recipient_details,
            shared_by=shared_by,
            shared_at=utc_now(),
            delivery_status=delivery_status,
            failure_reason=failure_reason,
        )
        return await self.share_log_repo.create(entry)

    async def get_report_share_history(
        self,
        report_id: int,
        current_user,
        *,
        page: int = 1,
        size: int = 50,
    ) -> LabReportShareHistoryResponse:
        """Return paginated sharing history for a specific lab report."""
        from app.core.dependencies import resolve_tenant_id
        from app.models.patient_model import Patient

        hospital_id = resolve_tenant_id(current_user)
        report = await self.report_repo.get_by_id(report_id, hospital_id=hospital_id)
        if not report:
            raise NotFoundException("Lab report not found")

        await self._validate_lab_report_access(
            report,
            current_user,
            "read",
            hospital_id=hospital_id,
        )

        order = await self.order_repo.get_by_id(report.test_order_id, hospital_id=hospital_id)
        if not order:
            raise NotFoundException("Associated test order not found")

        patient = await self.db.get(Patient, order.patient_id)
        if not patient:
            raise NotFoundException("Associated patient record not found")

        role_name = (
            current_user.role.name.lower().strip()
            if current_user and current_user.role and current_user.role.name
            else ""
        )
        if role_name == "patient" and patient.user_id != current_user.id:
            raise ForbiddenException("You can only view sharing history for your own lab reports.")

        skip = (page - 1) * size
        rows = await self.share_log_repo.list_by_report_id(
            report.id,
            hospital_id=hospital_id,
            skip=skip,
            limit=size,
        )
        total = await self.share_log_repo.count_by_report_id(
            report.id,
            hospital_id=hospital_id,
        )
        pages = math.ceil(total / size) if size and total else (1 if total == 0 else 0)

        default_patient_code = patient.patient_code
        default_patient_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip() or None

        items = self._serialize_share_history_items(
            rows,
            default_report_number=report.report_number,
            default_patient_code=default_patient_code,
            default_patient_name=default_patient_name,
        )

        return LabReportShareHistoryResponse(
            report_id=report.id,
            report_number=report.report_number,
            patient_id=patient.id,
            items=items,
            total=total,
            page=page,
            size=size,
            pages=pages,
        )

    @staticmethod
    def _serialize_share_history_items(
        rows: list[LabReportShareLog],
        *,
        default_report_number: str | None = None,
        default_patient_code: str | None = None,
        default_patient_name: str | None = None,
    ) -> list[LabReportShareHistoryItem]:
        items: list[LabReportShareHistoryItem] = []
        for row in rows:
            sharer = getattr(row, "shared_by_user", None)
            row_patient = getattr(row, "patient", None)
            row_report = getattr(row, "report", None)
            row_patient_name = (
                f"{row_patient.first_name or ''} {row_patient.last_name or ''}".strip()
                if row_patient
                else default_patient_name
            )
            items.append(
                LabReportShareHistoryItem(
                    id=row.id,
                    report_id=row.report_id,
                    report_number=(getattr(row_report, "report_number", None) if row_report else None)
                    or default_report_number,
                    patient_id=row.patient_id,
                    patient_code=(getattr(row_patient, "patient_code", None) if row_patient else None)
                    or default_patient_code,
                    patient_name=row_patient_name or default_patient_name,
                    sharing_method=row.sharing_method,
                    recipient_details=row.recipient_details,
                    shared_by=row.shared_by,
                    shared_by_name=getattr(sharer, "full_name", None) if sharer else None,
                    shared_by_email=getattr(sharer, "email", None) if sharer else None,
                    shared_at=row.shared_at,
                    delivery_status=row.delivery_status,
                    failure_reason=row.failure_reason,
                )
            )
        return items

    async def list_report_share_history(
        self,
        current_user,
        *,
        page: int = 1,
        size: int = 50,
        report_id: int | None = None,
        patient_id: int | None = None,
        sharing_method: str | None = None,
        delivery_status: str | None = None,
    ) -> PaginatedResult[LabReportShareHistoryItem]:
        """Return paginated sharing history across lab reports with optional filters."""
        from app.core.dependencies import resolve_tenant_id
        from app.models.patient_model import Patient

        hospital_id = resolve_tenant_id(current_user)
        role_name = (
            current_user.role.name.lower().strip()
            if current_user and current_user.role and current_user.role.name
            else ""
        )

        patient_ids_scope: list[int] | None = None
        if role_name == "patient":
            pat_stmt = select(Patient.id).where(Patient.user_id == current_user.id)
            if hospital_id is not None:
                pat_stmt = pat_stmt.where(Patient.hospital_id == hospital_id)
            owned_ids = list((await self.db.execute(pat_stmt)).scalars().all())
            if patient_id is not None and patient_id not in owned_ids:
                raise ForbiddenException("You can only view sharing history for your own lab reports.")
            if not owned_ids:
                return build_paginated_result(items=[], total=0, page=page, size=size)
            patient_ids_scope = owned_ids

        skip = (page - 1) * size
        rows = await self.share_log_repo.list_all(
            hospital_id=hospital_id,
            report_id=report_id,
            patient_id=patient_id,
            patient_ids=patient_ids_scope,
            sharing_method=sharing_method,
            delivery_status=delivery_status,
            skip=skip,
            limit=size,
        )
        total = await self.share_log_repo.count_all(
            hospital_id=hospital_id,
            report_id=report_id,
            patient_id=patient_id,
            patient_ids=patient_ids_scope,
            sharing_method=sharing_method,
            delivery_status=delivery_status,
        )
        items = self._serialize_share_history_items(rows)
        return build_paginated_result(items=items, total=total, page=page, size=size)

    async def process_report_ocr(self, order_id: int, file: UploadFile, current_user) -> dict:
        import os
        import json
        from uuid import uuid4
        import aiofiles
        import logging
        from sqlalchemy import select, func
        from app.core.config import settings
        from app.core.constants import LabOrderStatus, LabReportStatus, SampleStatus
        from app.core.exceptions import BadRequestException, NotFoundException
        from app.models.lab_model import LabReport, TestResult, LabTest
        from app.schemas.lab_schema import ExtractedLabReport
        from app.utils.ocr import extract_text_from_image_bytes, extract_text_from_pdf_bytes

        logger = logging.getLogger("nexacare.lab.service")

        # 1. Retrieve and validate TestOrder
        order = await self.order_repo.get_by_id(order_id)
        if not order:
            raise NotFoundException("Test order not found")

        # 2. Check if sample has been collected
        sample = await self.sample_repo.get_by_test_order(order_id)
        if not sample or sample.status != SampleStatus.COLLECTED:
            raise BadRequestException(
                "Cannot process OCR report: Sample has not been collected for this test order"
            )

        # 3. Validate file size and extension
        file_size = getattr(file, "size", None)
        if file_size is None:
            # Fallback: read file to get size, then seek back to 0
            content = await file.read()
            file_size = len(content)
            await file.seek(0)

        max_size_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
        if file_size > max_size_bytes:
            raise BadRequestException(f"File size exceeds limit of {settings.MAX_UPLOAD_SIZE_MB}MB")

        file_ext = os.path.splitext(file.filename)[1].lower()
        if file_ext not in [".pdf", ".png", ".jpg", ".jpeg"]:
            raise BadRequestException("Invalid file type. Supported types: PDF, PNG, JPG, JPEG")

        # 4. Save uploaded file to disk
        import time
        t_start = time.time()

        upload_dir = os.path.join(settings.UPLOAD_DIR, "lab_reports")
        os.makedirs(upload_dir, exist_ok=True)

        file_uuid = str(uuid4())
        file_name = f"{file_uuid}{file_ext}"
        disk_path = os.path.join(settings.UPLOAD_DIR, "lab_reports", file_name)

        # Read file bytes once to save locally, run OCR, and upload to S3
        file_bytes = await file.read()

        # Write to local disk
        async with aiofiles.open(disk_path, "wb") as f:
            await f.write(file_bytes)

        t_save = time.time()
        logger.info(f"TIMING: File read and local save took {t_save - t_start:.2f} seconds")

        # Try to upload to AWS S3
        from io import BytesIO
        from app.utils.s3 import upload_file_to_s3

        s3_url = upload_file_to_s3(
            BytesIO(file_bytes),
            f"lab_reports/{file_name}",
            file.content_type
        )
        if s3_url:
            file_path = s3_url
        else:
            file_path = os.path.join("uploads/lab_reports", file_name)

        t_s3 = time.time()
        logger.info(f"TIMING: AWS S3 upload attempt took {t_s3 - t_save:.2f} seconds")

        # 5. Extract raw OCR text
        try:
            if file_ext == ".pdf":
                raw_text = extract_text_from_pdf_bytes(file_bytes)
            else:
                raw_text = extract_text_from_image_bytes(file_bytes)
        except Exception as e:
            logger.error(f"OCR processing failed: {e}")
            raise BadRequestException(f"OCR processing failed: {str(e)}")

        if not raw_text.strip():
            raise BadRequestException("OCR result is empty. No readable text found in the document.")

        t_ocr = time.time()
        logger.info(f"TIMING: PaddleOCR text extraction took {t_ocr - t_s3:.2f} seconds")

        # Save companion raw OCR text file to disk (and S3 if configured)
        raw_txt_name = f"{file_uuid}_raw_ocr.txt"
        raw_txt_disk_path = os.path.join(settings.UPLOAD_DIR, "lab_reports", raw_txt_name)
        async with aiofiles.open(raw_txt_disk_path, "w", encoding="utf-8") as f:
            await f.write(raw_text)

        upload_file_to_s3(
            BytesIO(raw_text.encode("utf-8")),
            f"lab_reports/{raw_txt_name}",
            "text/plain"
        )

        t_raw_txt = time.time()
        logger.info(f"TIMING: Raw OCR text saving took {t_raw_txt - t_ocr:.2f} seconds")

        # 6. Call Gemini LLM using google-genai
        from google import genai
        from google.genai import types

        import os
        api_key = (settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise BadRequestException("GEMINI_API_KEY environment variable is not set.")

        from app.models.lab_model import LabReport, TestResult, LabTest, LabOcrExtraction
        from app.models.patient_model import Patient

        try:
            client = genai.Client(api_key=api_key)
            model = settings.GEMINI_MODEL or "gemini-2.5-flash"

            system_prompt = (
                "You are an expert AI clinical data extractor.\n"
                "Analyze the provided document file and raw OCR text from a laboratory report and extract both the patient details and test results into the required structured JSON format.\n\n"
                "Schema fields to extract:\n"
                "- patient_code: The Patient ID / UHID / Patient Code / Reg No / MRN if present on the report (e.g. 'PAT-2026081800A1FE', '127', 'UHID-9812'). Otherwise null.\n"
                "- first_name: The patient's first name if clearly stated (e.g. 'Tom'). Otherwise null.\n"
                "- last_name: The patient's last name / surname if clearly stated (e.g. 'Patient'). Otherwise null.\n"
                "- test_results: List of extracted test parameters and results. Each item must have:\n"
                "  * test_name: The name of the test parameter/analyte (e.g. Hemoglobin, WBC, Platelets, TSH)\n"
                "  * result_value: The numeric or text value of the test result (e.g. '13.5', 'Positive')\n"
                "  * normal_range: The normal reference range if listed (e.g. '13-17', 'Negative')\n"
                "  * remarks: Any remarks, flags or notes specifically linked to this parameter (e.g. 'High', 'Low')\n\n"
                "CRITICAL RULES:\n"
                "1. Never invent or guess medical or patient values. If a value is missing or unclear, return null/empty according to the schema.\n"
                "2. Preserve the value exactly as extracted where possible (no rounding or conversions).\n"
                "3. Do not provide any medical diagnosis or interpretation. Only extract structured data.\n"
                "4. Extract multiple test results/parameters from the same report if present."
            )

            # Determine mime type based on file extension
            mime_type = "image/jpeg"
            if file_ext == ".pdf":
                mime_type = "application/pdf"
            elif file_ext == ".png":
                mime_type = "image/png"
            elif file_ext == ".webp":
                mime_type = "image/webp"
            elif file_ext == ".gif":
                mime_type = "image/gif"

            contents = [
                types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
                f"Raw OCR Text:\n{raw_text}\n\nAnalyze both the provided document file and the raw OCR text above to extract patient details and all parameters accurately."
            ]

            # List of models to try in case of 503 High Demand or transient unavailability
            models_to_try = [model]
            for fallback in ["gemini-2.5-flash", "gemini-1.5-flash", "gemini-2.0-flash"]:
                if fallback not in models_to_try:
                    models_to_try.append(fallback)

            response = None
            last_error = None
            for candidate_model in models_to_try:
                try:
                    logger.info(f"Attempting Gemini LLM extraction with model: {candidate_model}")
                    response = client.models.generate_content(
                        model=candidate_model,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            system_instruction=system_prompt,
                            temperature=0.0,
                            response_mime_type="application/json",
                            response_schema=ExtractedLabReport,
                        ),
                    )
                    model = candidate_model  # update to the successfully used model
                    break
                except Exception as ex:
                    last_error = ex
                    err_str = str(ex)
                    logger.warning(f"Model {candidate_model} failed with: {err_str}. Trying next fallback if available.")
                    # Continue trying next model if 503/429 or transient error
                    continue

            if response is None:
                raise last_error or Exception("All Gemini model attempts failed.")

            extracted_json = json.loads(response.text)
            report_data = ExtractedLabReport.model_validate(extracted_json)
        except Exception as e:
            logger.error(f"Gemini LLM extraction failed: {e}")
            raise BadRequestException(f"LLM extraction failed: {str(e)}")

        t_llm = time.time()
        logger.info(f"TIMING: Gemini LLM extraction took {t_llm - t_raw_txt:.2f} seconds")

        # 7. Map results to DB entities and run matching validation
        created_results = []
        unmatched_params = []

        from app.models.lab_model import LabReport, TestResult, LabTest, LabOcrExtraction, LabOcrExtractionItem
        from app.models.patient_model import Patient

        # 7. Match or Link Patient ID & Create LabOcrExtraction Record
        patient_id_for_extraction = order.patient_id
        if report_data.patient_code:
            matched_patient = await self.db.scalar(
                select(Patient).where(
                    (Patient.patient_code == report_data.patient_code.strip()) |
                    (Patient.id == (int(report_data.patient_code.strip()) if report_data.patient_code.strip().isdigit() else -1)),
                    Patient.is_deleted == False
                )
            )
            if matched_patient:
                patient_id_for_extraction = matched_patient.id

        ocr_extraction_record = LabOcrExtraction(
            test_order_id=order.id,
            patient_id=patient_id_for_extraction,
            report_id=None,
            extracted_patient_code=report_data.patient_code,
            extracted_first_name=report_data.first_name,
            extracted_last_name=report_data.last_name,
            file_path=file_path,
            status="pending_review",
            model_used=model,
            extracted_by=current_user.id
        )
        self.db.add(ocr_extraction_record)
        await self.db.flush()

        # 8. Insert Extracted Items into lab_ocr_extraction_items
        created_items = []
        unmatched_count = 0
        ordered_test_name = order.lab_test.test_name if order.lab_test else ""

        for param in report_data.test_results:
            if not param.test_name or not param.test_name.strip():
                continue

            # Matching validation against test catalog
            is_matched = False
            if ordered_test_name.lower().strip() == param.test_name.lower().strip():
                is_matched = True
            else:
                catalog_test_res = await self.db.execute(
                    select(LabTest).where(
                        func.lower(LabTest.test_name) == param.test_name.lower().strip(),
                        LabTest.is_active == True,
                        LabTest.is_deleted == False
                    )
                )
                if catalog_test_res.scalar_one_or_none():
                    is_matched = True

            if not is_matched:
                unmatched_count += 1

            extraction_item = LabOcrExtractionItem(
                ocr_extraction_id=ocr_extraction_record.id,
                parameter_name=param.test_name.strip(),
                result_value=param.result_value or "",
                normal_range=param.normal_range or None,
                unit=param.unit or None,
                remarks=param.remarks or "",
                is_matched_catalog=is_matched,
                status="completed" if is_matched else "pending"
            )
            self.db.add(extraction_item)
            created_items.append(extraction_item)

        await self.db.flush()

        # Update TestOrder status to in_progress
        order.status = LabOrderStatus.IN_PROGRESS
        await self.order_repo.update(order)

        # Create audit log
        await self.audit_repo.create(
            action="create",
            resource="lab_ocr_extraction",
            user_id=current_user.id,
            resource_id=str(ocr_extraction_record.id),
            details=f"OCR extracted {len(created_items)} items for review. File saved to {file_path}"
        )

        return {
            "ocr_extraction_id": ocr_extraction_record.id,
            "test_order_id": order.id,
            "test_order_number": order.order_number,
            "status": ocr_extraction_record.status,
            "file_path": file_path,
            "patient_info": {
                "patient_id": patient_id_for_extraction,
                "extracted_patient_code": report_data.patient_code,
                "extracted_first_name": report_data.first_name,
                "extracted_last_name": report_data.last_name,
            },
            "items": [
                {
                    "id": item.id,
                    "parameter_name": item.parameter_name,
                    "result_value": item.result_value,
                    "normal_range": item.normal_range,
                    "unit": item.unit,
                    "remarks": item.remarks,
                    "is_matched_catalog": item.is_matched_catalog,
                    "status": item.status,
                }
                for item in created_items
            ]
        }

    async def get_ocr_extraction(
        self,
        extraction_id: int,
        current_user=None,
        hospital_id: int | None = None,
    ) -> dict:
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.lab_model import LabOcrExtraction
        from app.core.exceptions import NotFoundException
        from app.core.dependencies import resolve_tenant_id

        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)

        query = (
            select(LabOcrExtraction)
            .where(LabOcrExtraction.id == extraction_id)
            .options(selectinload(LabOcrExtraction.items))
        )
        res = await self.db.execute(query)
        extraction = res.scalar_one_or_none()
        if not extraction:
            raise NotFoundException("OCR Extraction record not found")

        if target_hospital_id is not None:
            order = await self.order_repo.get_by_id(extraction.test_order_id, hospital_id=target_hospital_id)
            if not order:
                raise NotFoundException("OCR Extraction record not found in this hospital context.")

        return {
            "id": extraction.id,
            "test_order_id": extraction.test_order_id,
            "patient_id": extraction.patient_id,
            "report_id": extraction.report_id,
            "extracted_patient_code": extraction.extracted_patient_code,
            "extracted_first_name": extraction.extracted_first_name,
            "extracted_last_name": extraction.extracted_last_name,
            "file_path": extraction.file_path,
            "status": extraction.status,
            "model_used": extraction.model_used,
            "extracted_by": extraction.extracted_by,
            "created_at": extraction.created_at,
            "items": [
                {
                    "id": item.id,
                    "ocr_extraction_id": item.ocr_extraction_id,
                    "parameter_name": item.parameter_name,
                    "result_value": item.result_value,
                    "normal_range": item.normal_range,
                    "unit": item.unit,
                    "remarks": item.remarks,
                    "is_matched_catalog": item.is_matched_catalog,
                    "status": item.status,
                    "created_at": item.created_at,
                }
                for item in extraction.items
            ]
        }

    async def approve_ocr_extraction(
        self,
        extraction_id: int,
        data,
        current_user,
        hospital_id: int | None = None,
    ) -> dict:
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.lab_model import LabOcrExtraction, LabReport, TestResult
        from app.core.constants import LabReportStatus, LabOrderStatus
        from app.core.exceptions import BadRequestException, NotFoundException
        from app.core.dependencies import resolve_tenant_id

        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user else None)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant context is required.")

        query = (
            select(LabOcrExtraction)
            .where(LabOcrExtraction.id == extraction_id)
            .options(selectinload(LabOcrExtraction.items))
        )
        res = await self.db.execute(query)
        extraction = res.scalar_one_or_none()
        if not extraction:
            raise NotFoundException("OCR Extraction record not found")

        if extraction.status == "approved":
            raise BadRequestException("This OCR extraction has already been approved.")

        order = await self.order_repo.get_by_id(extraction.test_order_id, hospital_id=target_hospital_id)
        if not order:
            raise NotFoundException("Test order not found in this hospital context.")

        # 1. Insert approved items into test_results table
        created_results = []
        for item in data.items:
            test_result = TestResult(
                test_order_id=order.id,
                parameter_name=item.parameter_name.strip(),
                result_value=item.result_value or "",
                unit=item.unit,
                normal_range=item.normal_range,
                is_critical=item.is_critical,
                status="completed",
                entered_by=current_user.id,
                entered_at=utc_now(),
                document_url=extraction.file_path,
                remark=item.remarks or ""
            )
            self.db.add(test_result)
            created_results.append(test_result)

        # 2. Create official LabReport in draft status
        report = LabReport(
            test_order_id=order.id,
            report_number=generate_lab_report_number(),
            status=LabReportStatus.DRAFT,
            summary="Lab report generated from approved AI OCR extraction.",
            remarks=data.report_remarks or "AI OCR extraction verified and approved by laboratory staff.",
            report_path=extraction.file_path,
            generated_by=current_user.id,
            generated_at=utc_now()
        )
        self.db.add(report)
        await self.db.flush()

        # 3. Update extraction status to approved and link report_id
        extraction.status = "approved"
        extraction.report_id = report.id
        await self.db.flush()

        # 4. Update TestOrder status
        order.status = LabOrderStatus.IN_PROGRESS
        await self.order_repo.update(order)

        # 5. Audit Log
        await self.audit_repo.create(
            action="approve",
            resource="lab_ocr_extraction",
            user_id=current_user.id,
            resource_id=str(extraction.id),
            details=f"Approved OCR extraction ID {extraction.id}. Generated {len(created_results)} test_results and Report ID {report.id}."
        )

        await self._notify_report_technicians_safe(
            report=report,
            hospital_id=target_hospital_id or getattr(order, "hospital_id", None),
            title="Lab Report Created",
            message=f"Lab report {report.report_number} has been created (Draft) from OCR extraction and is ready for technician verification.",
            notification_type="LAB_REPORT_CREATED",
            priority="NORMAL",
            include_report_actors=False,
        )

        return {
            "message": "OCR extraction approved and results successfully transferred to test_results",
            "extraction_id": extraction.id,
            "status": extraction.status,
            "report_id": report.id,
            "report_number": report.report_number,
            "test_order_id": order.id,
            "test_results_count": len(created_results),
            "test_results": [
                {
                    "result_id": r.id,
                    "parameter_name": r.parameter_name,
                    "result_value": r.result_value,
                    "unit": r.unit,
                    "normal_range": r.normal_range,
                    "is_critical": r.is_critical,
                    "status": r.status
                }
                for r in created_results
            ]
        }


    async def generate_orders_bulk_template(self, current_user = None):
        from io import BytesIO
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
        from sqlalchemy import select
        from app.core.dependencies import resolve_tenant_id
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.models.lab_model import LabTest
        from app.models.appointment_model import Appointment

        hospital_id = resolve_tenant_id(current_user)

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Lab Orders Bulk Import"

        headers = [
            "Patient Name", "Doctor Name", "Lab Test Name", "Appointment Number", "priority", "notes"
        ]
        ws.append(headers)

        # Apply Header Styling
        ws.row_dimensions[1].height = 32
        ws.freeze_panes = "A2"

        header_font = Font(name="Calibri", size=12, bold=True, color="000000")
        header_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin_side = Side(style="thin", color="D3D3D3")
        header_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            cell.border = header_border

        # Fetch sample patient from this tenant
        sample_patient = "John Doe [PAT001]"
        p_stmt = select(Patient.first_name, Patient.last_name, Patient.patient_code).where(Patient.is_deleted == False)
        if hospital_id is not None:
            p_stmt = p_stmt.where(Patient.hospital_id == hospital_id)
        p_res = (await self.db.execute(p_stmt.limit(1))).first()
        if p_res:
            sample_patient = f"{p_res[0]} {p_res[1]} [{p_res[2]}]"

        # Fetch sample doctor from this tenant
        sample_doctor = "Dr. Sarah Connor [DOC001]"
        d_stmt = select(Doctor.first_name, Doctor.last_name, Doctor.doctor_code).where(Doctor.is_deleted == False)
        if hospital_id is not None:
            d_stmt = d_stmt.where(Doctor.hospital_id == hospital_id)
        d_res = (await self.db.execute(d_stmt.limit(1))).first()
        if d_res:
            sample_doctor = f"Dr. {d_res[0]} {d_res[1]} [{d_res[2]}]"

        # Fetch sample lab test from this tenant
        sample_test = "Complete Blood Count [CBC]"
        lt_stmt = select(LabTest.test_name, LabTest.test_code).where(LabTest.is_deleted == False, LabTest.is_active == True)
        if hospital_id is not None:
            lt_stmt = lt_stmt.where(LabTest.hospital_id == hospital_id)
        lt_res = (await self.db.execute(lt_stmt.limit(1))).first()
        if lt_res:
            sample_test = f"{lt_res[0]} [{lt_res[1]}]"

        # Fetch sample appointment from this tenant
        sample_appt = ""
        a_stmt = select(Appointment.appointment_number)
        if hospital_id is not None:
            a_stmt = a_stmt.where(Appointment.hospital_id == hospital_id)
        a_res = (await self.db.execute(a_stmt.limit(1))).first()
        if a_res:
            sample_appt = a_res[0]

        # One valid sample row
        ws.append([
            sample_patient,
            sample_doctor,
            sample_test,
            sample_appt,
            "normal",
            "Routine blood sugar test"
        ])

        column_widths = {
            1: 30,  # Patient Name
            2: 30,  # Doctor Name
            3: 35,  # Lab Test Name
            4: 25,  # Appointment Number
            5: 15,  # priority
            6: 30   # notes
        }
        for col_idx, width in column_widths.items():
            col_letter = get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = width

        # Worksheet 2: Available Lab Tests for reference
        ref_tests_stmt = select(LabTest.test_name, LabTest.test_code, LabTest.category, LabTest.price).where(
            LabTest.is_deleted == False,
            LabTest.is_active == True
        )
        if hospital_id is not None:
            ref_tests_stmt = ref_tests_stmt.where(LabTest.hospital_id == hospital_id)
        ref_tests = (await self.db.execute(ref_tests_stmt.order_by(LabTest.test_name))).all()

        if ref_tests:
            ws_ref = wb.create_sheet(title="Reference - Available Tests")
            ref_headers = ["Test Name", "Test Code", "Category", "Price", "Format for Upload"]
            ws_ref.append(ref_headers)
            ws_ref.row_dimensions[1].height = 28
            for col_idx in range(1, len(ref_headers) + 1):
                cell = ws_ref.cell(row=1, column=col_idx)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_alignment
                cell.border = header_border

            for t in ref_tests:
                ws_ref.append([
                    t[0],
                    t[1],
                    t[2] or "",
                    float(t[3]) if t[3] is not None else 0.0,
                    f"{t[0]} [{t[1]}]"
                ])
            ref_col_widths = {1: 30, 2: 18, 3: 20, 4: 15, 5: 35}
            for col_idx, width in ref_col_widths.items():
                col_letter = get_column_letter(col_idx)
                ws_ref.column_dimensions[col_letter].width = width

        wb.active = 0
        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    async def import_orders_from_excel(self, file, user_id: int, current_user = None) -> dict:
        from io import BytesIO
        from pydantic import ValidationError
        import openpyxl
        from app.core.dependencies import resolve_tenant_id
        from app.models.user_model import User

        hospital_id = resolve_tenant_id(current_user)
        actor_for_order = current_user
        if hospital_id is None and user_id:
            actor = await self.db.get(User, user_id)
            if actor:
                hospital_id = resolve_tenant_id(actor)
                if actor_for_order is None:
                    actor_for_order = actor

        contents = await file.read()
        wb = openpyxl.load_workbook(BytesIO(contents))
        ws = wb.active

        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        if not header_row:
            raise BadRequestException("The uploaded file is empty or has no headers.")

        headers = [str(h).strip().lower() for h in header_row if h is not None]
        required_headers = {"patient name", "lab test name"}
        if not required_headers.issubset(set(headers)):
            raise BadRequestException("Missing required headers in the upload template.")

        total_rows = 0
        created = 0
        failed = 0
        errors = []

        seen_keys = set()

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if all(cell is None for cell in row):
                continue

            total_rows += 1
            row_dict = {}
            for header, val in zip(headers, row):
                if val is None or str(val).strip() == "":
                    row_dict[header] = None
                else:
                    row_dict[header] = val

            try:
                import re

                # Helper function to normalize Excel numeric IDs safely
                def normalize_id(val, field_name):
                    if val is None:
                        return None
                    try:
                        f_val = float(val)
                        if not f_val.is_integer():
                            raise ValueError()
                        return int(f_val)
                    except (ValueError, TypeError):
                        raise BadRequestException(f"Invalid integer value for {field_name}: {val}")

                def parse_name_and_code(val, field_name, required=False):
                    if val is None or str(val).strip() == "":
                        if required:
                            raise BadRequestException(f"{field_name} is required.")
                        return None, None
                    val_str = str(val).strip()
                    match = re.search(r"\[(.*?)\]", val_str)
                    if match:
                        code = match.group(1).strip()
                        name = val_str[:match.start()].strip()
                        return name, code
                    return val_str, None

                def extract_code(val, field_name, expected_format, required=False) -> str | None:
                    _, code = parse_name_and_code(val, field_name, required=required)
                    if val is not None and str(val).strip() != "" and not code:
                        raise BadRequestException(f"Invalid {field_name} format. Expected: {expected_format}")
                    return code

                p_name, patient_code = parse_name_and_code(row_dict.get("patient name"), "Patient Name", required=True)
                from app.models.patient_model import Patient
                patient_id = None
                if patient_code:
                    p_stmt = select(Patient.id).where(Patient.patient_code == patient_code, Patient.is_deleted == False)
                    if hospital_id is not None:
                        p_stmt = p_stmt.where(Patient.hospital_id == hospital_id)
                    p_res = await self.db.execute(p_stmt)
                    patient_id = p_res.scalar_one_or_none()
                    if patient_id is None:
                        raise BadRequestException(f"Patient with code {patient_code} not found")
                else:
                    p_stmt = select(Patient.id).where(
                        func.lower(func.concat(Patient.first_name, " ", Patient.last_name)) == p_name.lower(),
                        Patient.is_deleted == False
                    )
                    if hospital_id is not None:
                        p_stmt = p_stmt.where(Patient.hospital_id == hospital_id)
                    p_res = await self.db.execute(p_stmt)
                    p_ids = p_res.scalars().all()
                    if not p_ids:
                        raise BadRequestException(f"Patient with name '{p_name}' not found")
                    if len(p_ids) > 1:
                        raise BadRequestException(f"Multiple active patients found with name '{p_name}'. Please specify patient code.")
                    patient_id = p_ids[0]

                raw_lt = row_dict.get("lab test name")
                _, lab_test_code = parse_name_and_code(raw_lt, "Lab Test Name", required=True)
                from app.models.lab_model import LabTest
                lab_test_id = None
                if lab_test_code:
                    lt_stmt = select(LabTest.id).where(LabTest.test_code == lab_test_code, LabTest.is_deleted == False)
                    if hospital_id is not None:
                        lt_stmt = lt_stmt.where(LabTest.hospital_id == hospital_id)
                    lt_res = await self.db.execute(lt_stmt)
                    lab_test_id = lt_res.scalar_one_or_none()
                    if lab_test_id is None:
                        raise BadRequestException(f"Lab Test with code {lab_test_code} not found")
                else:
                    raw_lt_str = str(raw_lt).strip()
                    lt_stmt = select(LabTest.id).where(
                        (func.lower(LabTest.test_name) == raw_lt_str.lower()) | (func.lower(LabTest.test_code) == raw_lt_str.lower()),
                        LabTest.is_deleted == False
                    )
                    if hospital_id is not None:
                        lt_stmt = lt_stmt.where(LabTest.hospital_id == hospital_id)
                    lt_res = await self.db.execute(lt_stmt)
                    lt_ids = lt_res.scalars().all()
                    if not lt_ids:
                        raise BadRequestException(f"Lab Test with name '{raw_lt_str}' not found")
                    if len(lt_ids) > 1:
                        raise BadRequestException(f"Multiple lab tests found with name '{raw_lt_str}'. Please specify test code.")
                    lab_test_id = lt_ids[0]

                d_name, doctor_code = parse_name_and_code(row_dict.get("doctor name"), "Doctor Name", required=False)
                doctor_id = None
                if doctor_code:
                    from app.models.doctor_model import Doctor
                    d_stmt = select(Doctor.id).where(Doctor.doctor_code == doctor_code, Doctor.is_deleted == False)
                    if hospital_id is not None:
                        d_stmt = d_stmt.where(Doctor.hospital_id == hospital_id)
                    d_res = await self.db.execute(d_stmt)
                    doctor_id = d_res.scalar_one_or_none()
                    if doctor_id is None:
                        raise BadRequestException(f"Doctor with code {doctor_code} not found")
                elif d_name:
                    clean_d_name = d_name
                    if clean_d_name.lower().startswith("dr."):
                        clean_d_name = clean_d_name[3:].strip()
                    elif clean_d_name.lower().startswith("dr "):
                        clean_d_name = clean_d_name[3:].strip()

                    from app.models.doctor_model import Doctor
                    d_stmt = select(Doctor.id).where(
                        func.lower(func.concat(Doctor.first_name, " ", Doctor.last_name)) == clean_d_name.lower(),
                        Doctor.is_deleted == False
                    )
                    if hospital_id is not None:
                        d_stmt = d_stmt.where(Doctor.hospital_id == hospital_id)
                    d_res = await self.db.execute(d_stmt)
                    d_ids = d_res.scalars().all()
                    if not d_ids:
                        raise BadRequestException(f"Doctor with name '{d_name}' not found")
                    if len(d_ids) > 1:
                        raise BadRequestException(f"Multiple active doctors found with name '{d_name}'. Please specify doctor code.")
                    doctor_id = d_ids[0]

                appointment_id = None
                appt_num_raw = row_dict.get("appointment number")
                if appt_num_raw is not None and str(appt_num_raw).strip() != "":
                    appt_num = str(appt_num_raw).strip()
                    from app.models.appointment_model import Appointment
                    a_stmt = select(Appointment.id).where(Appointment.appointment_number == appt_num)
                    if hospital_id is not None:
                        a_stmt = a_stmt.where(Appointment.hospital_id == hospital_id)
                    a_res = await self.db.execute(a_stmt)
                    appointment_id = a_res.scalar_one_or_none()
                    if appointment_id is None:
                        raise BadRequestException(f"Appointment with number {appt_num} not found")

                priority = "normal"
                priority_raw = row_dict.get("priority")
                if priority_raw is not None and str(priority_raw).strip() != "":
                    priority = str(priority_raw).strip()

                notes = None
                notes_raw = row_dict.get("notes")
                if notes_raw is not None:
                    notes = str(notes_raw).strip()

                # Duplicate detection in sheet: (patient_id, lab_test_id, appointment_id)
                dup_key = (patient_id, lab_test_id, appointment_id)
                if dup_key in seen_keys:
                    raise BadRequestException("Duplicate test order found in upload file.")
                seen_keys.add(dup_key)

                # Validate with TestOrderCreate
                order_create = TestOrderCreate(
                    patient_id=patient_id,
                    doctor_id=doctor_id,
                    lab_test_ids=[lab_test_id],
                    appointment_id=appointment_id,
                    priority=priority,
                    notes=notes
                )

                await self.create_order(order_create, user_id, current_user=actor_for_order)
                created += 1

            except ValidationError as e:
                failed += 1
                err_msg = "; ".join([f"{'.'.join(str(loc) for loc in error['loc'])}: {error['msg']}" for error in e.errors()])
                errors.append({
                    "row": row_idx,
                    "error": err_msg
                })
            except ConflictException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except NotFoundException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except BadRequestException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except Exception as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e)
                })

        await self.db.flush()
        return {
            "total_rows": total_rows,
            "created": created,
            "failed": failed,
            "errors": errors
        }

    async def export_orders(
        self,
        format_type: str,
        status: str | None = None,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        current_user = None
    ):
        from io import BytesIO
        from datetime import datetime, date
        from sqlalchemy import select
        from app.core.dependencies import resolve_tenant_id

        hospital_id = resolve_tenant_id(current_user)

        patient_ids = patient_id
        resolved_doctor_id = doctor_id
        department_id = None

        if current_user:
            role_name = current_user.role.name.lower() if current_user.role else ""
            if role_name == "doctor":
                pass
            elif role_name == "patient":
                from app.services.patient_service import PatientService
                allowed_patient_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
                if not allowed_patient_ids:
                    return b"", "application/pdf"
                if patient_id is not None:
                    if patient_id not in allowed_patient_ids:
                        return b"", "application/pdf"
                    patient_ids = patient_id
                else:
                    patient_ids = allowed_patient_ids
            elif role_name in ["lab technician", "lab_technician"]:
                pass
            elif role_name == "nurse":
                from app.models.nurse_model import Nurse, NursePatientAssignment
                nurse_stmt = select(Nurse).where(Nurse.user_id == current_user.id)
                if hospital_id is not None:
                    nurse_stmt = nurse_stmt.where(Nurse.hospital_id == hospital_id)
                res = await self.db.execute(nurse_stmt)
                nurse = res.scalar_one_or_none()
                if not nurse:
                    return b"", "application/pdf"

                # Fetch active assigned patient IDs
                assignment_res = await self.db.execute(
                    select(NursePatientAssignment.patient_id)
                    .where(
                        NursePatientAssignment.nurse_id == nurse.id,
                        NursePatientAssignment.status == "Active"
                    )
                )
                assigned_patient_ids = [row[0] for row in assignment_res.all()]
                if not assigned_patient_ids:
                    return b"", "application/pdf"

                if patient_id is not None:
                    if patient_id not in assigned_patient_ids:
                        return b"", "application/pdf"
                    patient_ids = patient_id
                else:
                    patient_ids = assigned_patient_ids

        # Fetch active test orders scoped by hospital_id
        orders = await self.order_repo.get_all_active(
            status=status,
            patient_id=patient_ids,
            doctor_id=resolved_doctor_id,
            department_id=department_id,
            hospital_id=hospital_id,
        )

        # Map patient details
        from app.models.patient_model import Patient
        p_stmt = select(Patient.id, Patient.first_name, Patient.last_name, Patient.patient_code).where(Patient.is_deleted == False)
        if hospital_id is not None:
            p_stmt = p_stmt.where(Patient.hospital_id == hospital_id)
        p_res = await self.db.execute(p_stmt)
        patient_data = p_res.all()
        patients_map = {row[0]: f"{row[1]} {row[2]}" for row in patient_data}
        patient_codes_map = {row[0]: row[3] for row in patient_data}

        # Map doctor details
        from app.models.doctor_model import Doctor
        d_stmt = select(Doctor.id, Doctor.first_name, Doctor.last_name, Doctor.doctor_code).where(Doctor.is_deleted == False)
        if hospital_id is not None:
            d_stmt = d_stmt.where(Doctor.hospital_id == hospital_id)
        d_res = await self.db.execute(d_stmt)
        doctor_data = d_res.all()
        doctors_map = {row[0]: f"Dr. {row[1]} {row[2]}" for row in doctor_data}
        doctor_codes_map = {row[0]: row[3] for row in doctor_data}

        # Map appointment numbers
        from app.models.appointment_model import Appointment
        a_stmt = select(Appointment.id, Appointment.appointment_number)
        if hospital_id is not None:
            a_stmt = a_stmt.where(Appointment.hospital_id == hospital_id)
        a_res = await self.db.execute(a_stmt)
        appointments_map = {row[0]: row[1] for row in a_res.all()}

        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell
        from app.utils.excel_branding import apply_excel_hospital_header, style_excel_header_row, auto_fit_columns

        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)

        if format_type == "excel":
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Lab Test Orders"

            headers = [
                "Sr. No.", "order_number", "Patient Name", "Doctor Name",
                "Lab Test Name", "department_id", "Appointment Number", "status", "priority", "notes",
                "ordered_at", "completed_at", "created_at",
                "lab_test_test_code", "lab_test_category",
                "lab_test_description", "lab_test_price", "lab_test_sample_type",
                "lab_test_turnaround_hours", "lab_test_normal_range",
                "lab_test_is_active", "lab_test_department_id", "lab_test_doctor_id"
            ]

            hdr_row = apply_excel_hospital_header(ws, branding, "Lab Test Orders Export", total_records=len(orders))
            style_excel_header_row(ws, headers, header_row_idx=hdr_row)

            for sr_no, o in enumerate(orders, start=1):
                med = o.lab_test
                p_name_formatted = patients_map.get(o.patient_id, "") if o.patient_id in patients_map else ""
                d_name_formatted = doctors_map.get(o.doctor_id, "") if o.doctor_id and o.doctor_id in doctors_map else ""
                t_name_formatted = f"{med.test_name} [{med.test_code}]" if med else ""
                appt_num_val = appointments_map.get(o.appointment_id, "") if o.appointment_id else ""

                row = [
                    sanitize_excel_cell(sr_no),
                    sanitize_excel_cell(o.order_number),
                    sanitize_excel_cell(p_name_formatted),
                    sanitize_excel_cell(d_name_formatted),
                    sanitize_excel_cell(t_name_formatted),
                    sanitize_excel_cell(o.department_id),
                    sanitize_excel_cell(appt_num_val),
                    sanitize_excel_cell(o.status),
                    sanitize_excel_cell(o.priority),
                    sanitize_excel_cell(o.notes or ""),
                    sanitize_excel_cell(format_datetime_ist_12h(o.ordered_at, assume_utc_if_naive=True, empty="") if isinstance(o.ordered_at, datetime) else str(o.ordered_at)),
                    sanitize_excel_cell(format_datetime_ist_12h(o.completed_at, assume_utc_if_naive=True, empty="") if isinstance(o.completed_at, datetime) else (str(o.completed_at) if o.completed_at else "")),
                    sanitize_excel_cell(format_datetime_ist_12h(o.created_at, assume_utc_if_naive=True, empty="") if isinstance(o.created_at, datetime) else str(o.created_at)),
                    sanitize_excel_cell(med.test_code if med else ""),
                    sanitize_excel_cell(med.category if med else ""),
                    sanitize_excel_cell(med.description or "" if med else ""),
                    sanitize_excel_cell(f"₹{med.price:.2f}" if med and med.price is not None else ""),
                    sanitize_excel_cell(med.sample_type if med else ""),
                    sanitize_excel_cell(med.turnaround_hours if med else ""),
                    sanitize_excel_cell(med.normal_range or "" if med else ""),
                    sanitize_excel_cell("Active" if med and med.is_active else "Inactive" if med else ""),
                    sanitize_excel_cell(med.department_id if med else ""),
                    sanitize_excel_cell(med.doctor_id if med else "")
                ]
                ws.append(row)

            auto_fit_columns(ws)

            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        elif format_type == "pdf":
            from jinja2 import Environment, FileSystemLoader
            from app.utils.pdf_generator import html_to_pdf
            from app.utils.helpers import get_now_ist
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from xhtml2pdf import default
            import os

            font_path = os.path.abspath("app/static/fonts/DejaVuSans.ttf")
            if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames() and os.path.exists(font_path):
                pdfmetrics.registerFont(TTFont("DejaVuSans", font_path))

            default.DEFAULT_FONT["dejavusans"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-bold"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-oblique"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-boldoblique"] = "DejaVuSans"

            env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
            template = env.get_template("lab_orders_export_template.html")

            def wrap_unbroken_text(text: str, max_chars: int = 12) -> str:
                if not text:
                    return ""
                words = text.split(" ")
                processed_words = []
                for word in words:
                    if len(word) > max_chars:
                        chunks = [word[i:i+max_chars] for i in range(0, len(word), max_chars)]
                        processed_words.append("\u200b".join(chunks))
                    else:
                        processed_words.append(word)
                return " ".join(processed_words)

            formatted_orders = []
            for o in orders:
                med = o.lab_test
                formatted_orders.append({
                    "id": o.id,
                    "order_number": o.order_number,
                    "patient_id": o.patient_id,
                    "patient_name": patients_map.get(o.patient_id, ""),
                    "doctor_id": o.doctor_id,
                    "doctor_name": doctors_map.get(o.doctor_id, "") if o.doctor_id else "",
                    "appointment_id": o.appointment_id,
                    "appointment_number": appointments_map.get(o.appointment_id, "") if o.appointment_id else "",
                    "department_id": o.department_id,
                    "status": o.status,
                    "priority": o.priority,
                    "notes": wrap_unbroken_text(o.notes, max_chars=12) if o.notes else "",
                    "ordered_at": format_datetime_ist_12h(o.ordered_at, assume_utc_if_naive=True, empty="") if isinstance(o.ordered_at, datetime) else str(o.ordered_at),
                    "completed_at": format_datetime_ist_12h(o.completed_at, assume_utc_if_naive=True, empty="") if isinstance(o.completed_at, datetime) else (str(o.completed_at) if o.completed_at else ""),
                    "lab_test_test_code": med.test_code if med else "",
                    "lab_test_test_name": med.test_name if med else "",
                    "lab_test_category": med.category if med else "",
                    "lab_test_sample_type": med.sample_type if med else "",
                    "lab_test_price": med.price if med else 0.0
                })

            html_content = template.render(
                orders=formatted_orders,
                generated_at=format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
                hospital_name=branding.hospital_name,
                hospital_address=branding.hospital_address,
                hospital_phone=branding.hospital_phone,
                hospital_email=branding.hospital_email,
                hospital_website=branding.hospital_website,
                logo_data_uri=branding.logo_data_uri,
                logo_base64=branding.logo_base64,
                is_nabh_accredited=branding.is_nabh_accredited,
                accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
                report_title="Lab Orders Report",
                total_records=len(orders),
            )

            pdf_data = html_to_pdf(html_content)
            return pdf_data, "application/pdf"
        else:
            raise BadRequestException("Invalid format specified for export")
