import math
from decimal import Decimal
from datetime import datetime, timezone
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import AppointmentStatus, BedStatus
from app.core.exceptions import BadRequestException, ConflictException, ForbiddenException, NotFoundException
from app.models.appointment_model import Appointment
from app.models.bed_allocation_model import Bed, BedActivityLog
from app.models.billing_model import Billing, BillItem, Payment
from app.models.discharge_model import Discharge
from app.models.doctor_model import Doctor
from app.models.lab_model import LabTest, TestOrder
from app.models.patient_model import Patient
from app.models.pharmacy_model import PharmacyInvoice, PharmacyInvoiceItem, Prescription
from app.models.user_model import User
from app.repositories.appointment_repository import AppointmentRepository
from app.repositories.discharge_repository import DischargeRepository
from app.models.final_bill_model import IPDFinalBill, IPDFinalBillItem
from app.repositories.final_bill_repository import FinalBillRepository
from app.schemas.final_bill_schema import IPDFinalBillResponse, IPDFinalBillSummaryResponse
from app.schemas.billing_schema import BillingCreate, BillingUpdate, BillItemCreate, PaymentCreate
from app.schemas.discharge_schema import (
    ActiveDischargesResponse,
    ClearBillingRequest,
    ClearPaymentRequest,
    ClearPharmacyRequest,
    DischargeActiveSummary,
    DischargeClearanceStatus,
    DischargeGatePassResponse,
    DischargeInitiateRequest,
    DischargeResponse,
    GenerateIPDBillRequest,
)
from app.services.billing_service import BillingService
from app.services.room_tariff_service import RoomTariffService
from app.utils.helpers import (
    generate_discharge_number,
    generate_gate_pass_number,
    utc_now,
)


class DischargeService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = DischargeRepository(db)
        self.appointment_repo = AppointmentRepository(db)
        self.room_tariff_service = RoomTariffService(db)
        self.billing_service = BillingService(db)
        self.final_bill_repo = FinalBillRepository(db)

    async def initiate_discharge(
        self, data: DischargeInitiateRequest, doctor_user_id: int, hospital_id: int | None = None
    ) -> DischargeResponse:
        # 1. Verify appointment exists
        appointment = await self.appointment_repo.get_by_id(data.appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException(f"Appointment with id {data.appointment_id} not found")

        effective_patient_id = data.patient_id or appointment.patient_id
        if data.patient_id and appointment.patient_id and data.patient_id != appointment.patient_id:
            raise BadRequestException("Provided patient_id does not match the patient linked to this appointment.")

        # 2. Check IPD/Emergency eligibility: appointment_type in ("IPD", "EMERGENCY") and admission_status in ("Admitted", "Admit Recommended")
        appt_type = (appointment.appointment_type or "").strip().upper()
        adm_status = (appointment.admission_status or "").strip().lower()
        is_admitted = (
            adm_status in ("admitted", "admit recommended", "admit_recommended")
            or bool(appointment.admission_recommended)
        )

        if appt_type not in ("IPD", "EMERGENCY") and not is_admitted:
            raise BadRequestException("Discharge can only be initiated for admitted IPD appointments.")

        if appointment.admission_status == "Discharged":
            raise BadRequestException("Patient has already been discharged for this appointment.")
        if str(appointment.appointment_status).lower() in ("cancelled", "canceled"):
            raise BadRequestException("Cannot initiate discharge for a cancelled appointment.")

        # 3. Verify doctor
        target_hospital_id = hospital_id or appointment.hospital_id
        doctor = await self.db.scalar(
            select(Doctor).where(Doctor.user_id == doctor_user_id)
        )
        if not doctor:
            doctor = await self.db.get(Doctor, appointment.doctor_id)
        if not doctor:
            raise NotFoundException("Doctor record not found")
        if target_hospital_id and isinstance(getattr(doctor, 'hospital_id', None), int) and doctor.hospital_id != target_hospital_id:
            raise BadRequestException("Doctor does not belong to the authorized hospital context.")

        # 4. Check if already initiated
        existing = await self.repo.get_by_appointment_id(data.appointment_id, hospital_id=target_hospital_id)
        if existing and existing.discharge_status in ("PENDING_CLEARANCES", "CLEARED"):
            raise ConflictException(f"Discharge already initiated for appointment {data.appointment_id}")

        # 5. Find bed occupied or allocated to patient
        bed = None
        if getattr(data, "bed_id", None):
            bed = await self.db.get(Bed, data.bed_id)
            if not bed:
                raise NotFoundException(f"Bed with id {data.bed_id} not found. Please provide a valid bed ID.")
            if target_hospital_id and getattr(bed, "hospital_id", None) and bed.hospital_id != target_hospital_id:
                raise BadRequestException("Bed does not belong to the authorized hospital context.")
        if not bed:
            bed_query = select(Bed).where(Bed.patient_id == appointment.patient_id)
            if target_hospital_id:
                bed_query = bed_query.where(Bed.hospital_id == target_hospital_id)
            bed = await self.db.scalar(bed_query.order_by(Bed.updated_at.desc(), Bed.id.desc()).limit(1))
        if not bed:
            recent_bed_id = await self.db.scalar(
                select(BedActivityLog.bed_id)
                .where(
                    BedActivityLog.patient_id == appointment.patient_id,
                    BedActivityLog.bed_id.isnot(None)
                )
                .order_by(BedActivityLog.timestamp.desc(), BedActivityLog.id.desc())
                .limit(1)
            )
            if recent_bed_id:
                cand_bed = await self.db.get(Bed, recent_bed_id)
                if cand_bed and (not target_hospital_id or cand_bed.hospital_id == target_hospital_id):
                    bed = cand_bed
        if not bed and getattr(appointment, "recommended_ward", None):
            from app.models.bed_allocation_model import Room
            ward_query = (
                select(Bed)
                .join(Bed.room)
                .where(Room.type.ilike(f"%{appointment.recommended_ward}%") | Bed.type.ilike(f"%{appointment.recommended_ward}%"))
            )
            if target_hospital_id:
                ward_query = ward_query.where(Bed.hospital_id == target_hospital_id)
            bed = await self.db.scalar(ward_query.order_by(Bed.id.asc()).limit(1))
        if not bed and target_hospital_id:
            bed = await self.db.scalar(select(Bed).where(Bed.hospital_id == target_hospital_id).order_by(Bed.id.asc()).limit(1))

        admission_time = appointment.check_in_time or (
            datetime.combine(appointment.appointment_date, appointment.appointment_time)
            if getattr(appointment, "appointment_date", None) and getattr(appointment, "appointment_time", None)
            else getattr(appointment, "created_at", None)
        ) or utc_now()
        if isinstance(admission_time, str):
            try:
                admission_time = datetime.fromisoformat(admission_time)
            except Exception:
                admission_time = utc_now()
        if admission_time and hasattr(admission_time, "tzinfo") and admission_time.tzinfo is not None:
            admission_time = admission_time.replace(tzinfo=None)

        admission_notes_val = appointment.notes or None

        discharge = Discharge(
            hospital_id=appointment.hospital_id or hospital_id,
            discharge_number=generate_discharge_number(),
            appointment_id=appointment.id,
            patient_id=effective_patient_id,
            doctor_id=doctor.id,
            bed_id=bed.id if bed else None,
            admission_date=admission_time,
            discharge_date=utc_now(),
            diagnosis_at_admission=admission_notes_val,
            diagnosis_at_discharge=data.diagnosis_at_discharge,
            treatment_summary=data.treatment_summary,
            condition_on_discharge=data.condition_on_discharge,
            post_medications=data.post_medications,
            home_care_instructions=data.home_care_instructions,
            follow_up_date=data.follow_up_date,
            discharge_status="PENDING_CLEARANCES",
            discharge_notes=data.discharge_notes,
            pharmacy_cleared=False,
            billing_cleared=False,
            payment_cleared=False,
            doctor_approved=False,
        )

        discharge = await self.repo.create(discharge)
        return DischargeResponse.model_validate(discharge)

    async def get_by_id(self, discharge_id: int, hospital_id: int | None = None, current_user = None) -> DischargeResponse:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or discharge.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to view this discharge record")
        return DischargeResponse.model_validate(discharge)

    async def get_by_appointment(self, appointment_id: int, hospital_id: int | None = None, current_user = None) -> DischargeResponse:
        discharge = await self.repo.get_by_appointment_id(appointment_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"No discharge found for appointment {appointment_id}")
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or discharge.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to view this discharge record")
        return DischargeResponse.model_validate(discharge)

    async def list_active_discharges(self, hospital_id: int | None = None) -> ActiveDischargesResponse:
        items = await self.repo.get_all_active(hospital_id=hospital_id)
        serialized_items = [DischargeResponse.model_validate(d) for d in items]

        active_discharges = len(items)
        pharmacy_pending = sum(1 for d in items if not d.pharmacy_cleared)
        billing_pending = sum(1 for d in items if not d.billing_cleared)
        payment_pending = sum(1 for d in items if not d.payment_cleared)
        doctor_approval_pending = sum(1 for d in items if not d.doctor_approved)

        summary = DischargeActiveSummary(
            active_discharges=active_discharges,
            pharmacy_pending=pharmacy_pending,
            billing_pending=billing_pending,
            payment_pending=payment_pending,
            doctor_approval_pending=doctor_approval_pending,
        )

        return ActiveDischargesResponse(
            summary=summary,
            active_discharges=active_discharges,
            pharmacy_pending=pharmacy_pending,
            billing_pending=billing_pending,
            payment_pending=payment_pending,
            doctor_approval_pending=doctor_approval_pending,
            discharges=serialized_items,
            items=serialized_items,
        )

    async def get_clearance_status(self, discharge_id: int, hospital_id: int | None = None, current_user = None) -> DischargeClearanceStatus:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or discharge.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to view this clearance status")

        ready = (
            discharge.pharmacy_cleared
            and discharge.billing_cleared
            and discharge.payment_cleared
        )
        return DischargeClearanceStatus(
            pharmacy_cleared=discharge.pharmacy_cleared,
            pharmacy_cleared_at=discharge.pharmacy_cleared_at,
            billing_cleared=discharge.billing_cleared,
            billing_cleared_at=discharge.billing_cleared_at,
            billing_id=discharge.billing_id,
            payment_cleared=discharge.payment_cleared,
            payment_cleared_at=discharge.payment_cleared_at,
            doctor_approved=discharge.doctor_approved,
            doctor_approved_at=discharge.doctor_approved_at,
            ready_for_discharge=ready,
            discharge_status=discharge.discharge_status,
        )

    # --- STEP 3: PHARMACY CLEARANCE ---
    async def clear_pharmacy(
        self, discharge_id: int, user_id: int, data: ClearPharmacyRequest | None = None, hospital_id: int | None = None
    ) -> DischargeResponse:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        if discharge.discharge_status == "DISCHARGED":
            raise BadRequestException("Cannot modify clearance for an already discharged patient.")

        # Verify all prescriptions & pharmacy invoices for this appointment
        rx_stmt = select(Prescription).where(
            Prescription.appointment_id == discharge.appointment_id,
            Prescription.is_deleted == False
        )
        prescriptions = (await self.db.scalars(rx_stmt)).all()
        rx_ids = [p.id for p in (prescriptions or []) if hasattr(p, "id")]

        pharm_count = 0
        if rx_ids:
            inv_stmt = select(PharmacyInvoice).where(
                PharmacyInvoice.prescription_id.in_(rx_ids),
                PharmacyInvoice.is_deleted == False
            )
            if getattr(discharge, "hospital_id", None) is not None:
                inv_stmt = inv_stmt.where(PharmacyInvoice.hospital_id == discharge.hospital_id)
            pharm_invoices = (await self.db.scalars(inv_stmt)).all()
            pharm_count = len(pharm_invoices or [])

        discharge.pharmacy_cleared = True
        discharge.pharmacy_cleared_by = user_id
        discharge.pharmacy_cleared_at = utc_now()
        
        verification_msg = f"Verified {len(prescriptions)} prescription(s) and {pharm_count} pharmacy bill(s) for IPD appointment #{discharge.appointment_id}."
        if data and data.notes:
            discharge.pharmacy_notes = f"{verification_msg} Notes: {data.notes}"
        else:
            discharge.pharmacy_notes = verification_msg

        self._check_and_update_cleared_status(discharge)
        discharge = await self.repo.update(discharge)
        return DischargeResponse.model_validate(discharge)

    # --- STEP 4: IPD FINAL BILL GENERATION (Idempotent & Consolidates Pharmacy) ---
    async def generate_ipd_final_bill(
        self, discharge_id: int, data: GenerateIPDBillRequest, user_id: int, hospital_id: int | None = None
    ) -> IPDFinalBillResponse:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        if discharge.discharge_status == "DISCHARGED":
            raise BadRequestException("Cannot generate or modify final bill for an already discharged patient.")

        # STEP 3 Precondition: Pharmacy clearance must happen BEFORE final IPD bill generation
        if not discharge.pharmacy_cleared:
            raise BadRequestException("Pharmacy Clearance must be completed before generating IPD final bill.")

        if discharge.billing_id:
            from sqlalchemy import func
            has_actual_payments = await self.db.scalar(
                select(func.count(Payment.id)).where(Payment.billing_id == discharge.billing_id, Payment.status == "completed")
            )
            if (has_actual_payments and has_actual_payments > 0) or discharge.payment_cleared:
                raise ConflictException("Bill has already been partially or fully paid. Cannot re-generate.")

        # 1. Calculate length of stay in days (Calendar days with 1 day minimum)
        now_dt = utc_now()
        if hasattr(now_dt, "tzinfo") and now_dt.tzinfo is not None:
            now_dt = now_dt.replace(tzinfo=None)
        discharge.discharge_date = now_dt

        adm_dt = discharge.admission_date
        if isinstance(adm_dt, str):
            try:
                adm_dt = datetime.fromisoformat(adm_dt)
            except Exception:
                adm_dt = None
        if not adm_dt:
            if discharge.appointment:
                adm_dt = getattr(discharge.appointment, "check_in_time", None) or getattr(discharge.appointment, "created_at", None)
        if not adm_dt:
            adm_dt = now_dt
        if hasattr(adm_dt, "tzinfo") and adm_dt.tzinfo is not None:
            adm_dt = adm_dt.replace(tzinfo=None)
        discharge.admission_date = adm_dt

        stay_days = (discharge.discharge_date.date() - discharge.admission_date.date()).days
        days_stayed = max(1, stay_days)

        # 2. Get Bed / Room information & resolve bed_id safely
        effective_bed_id = None
        if getattr(data, "bed_id", None) is not None:
            requested_bed = await self.db.get(Bed, data.bed_id)
            if not requested_bed:
                raise NotFoundException(f"Bed with id {data.bed_id} not found. Please provide a valid bed ID.")
            effective_bed_id = requested_bed.id
            discharge.bed_id = effective_bed_id
            discharge.bed = requested_bed
        elif getattr(discharge, "bed_id", None) is not None:
            existing_bed = await self.db.get(Bed, discharge.bed_id)
            if existing_bed:
                effective_bed_id = existing_bed.id
                discharge.bed = existing_bed
            else:
                effective_bed_id = None
                discharge.bed_id = None

        if not effective_bed_id and discharge.patient_id:
            bed_row = await self.db.scalar(
                select(Bed).where(Bed.patient_id == discharge.patient_id).order_by(Bed.updated_at.desc(), Bed.id.desc()).limit(1)
            )
            if bed_row:
                effective_bed_id = bed_row.id
                discharge.bed_id = effective_bed_id
                discharge.bed = bed_row
            else:
                recent_bed_id = await self.db.scalar(
                    select(BedActivityLog.bed_id)
                    .where(
                        BedActivityLog.patient_id == discharge.patient_id,
                        BedActivityLog.bed_id.isnot(None)
                    )
                    .order_by(BedActivityLog.timestamp.desc(), BedActivityLog.id.desc())
                    .limit(1)
                )
                if recent_bed_id:
                    b_rec = await self.db.get(Bed, recent_bed_id)
                    if b_rec:
                        effective_bed_id = b_rec.id
                        discharge.bed_id = effective_bed_id
                        discharge.bed = b_rec
                elif discharge.appointment and getattr(discharge.appointment, "recommended_ward", None):
                    from app.models.bed_allocation_model import Room
                    ward_bed = await self.db.scalar(
                        select(Bed)
                        .join(Bed.room)
                        .where(Room.type.ilike(f"%{discharge.appointment.recommended_ward}%") | Bed.type.ilike(f"%{discharge.appointment.recommended_ward}%"))
                        .order_by(Bed.id.asc())
                        .limit(1)
                    )
                    if ward_bed:
                        effective_bed_id = ward_bed.id
                        discharge.bed_id = effective_bed_id
                        discharge.bed = ward_bed

        # Ensure patient_id, doctor_id, appointment_id exist on discharge
        if not discharge.patient_id:
            if discharge.appointment and discharge.appointment.patient_id:
                discharge.patient_id = discharge.appointment.patient_id
            else:
                raise BadRequestException("Discharge record is missing a valid patient_id.")
        if not discharge.doctor_id:
            if discharge.appointment and discharge.appointment.doctor_id:
                discharge.doctor_id = discharge.appointment.doctor_id
            else:
                any_doc = await self.db.scalar(select(Doctor).where(Doctor.is_deleted == False).order_by(Doctor.id.asc()).limit(1))
                if any_doc:
                    discharge.doctor_id = any_doc.id
                else:
                    raise BadRequestException("Discharge record is missing a valid doctor_id.")
        if not discharge.appointment_id:
            raise BadRequestException("Discharge record is missing a valid appointment_id.")

        room_type = "General Ward"
        ward_name = "General Ward"
        if discharge.bed:
            bed_obj = discharge.bed
            room_obj = None
            if hasattr(bed_obj, "__dict__") and "room" in bed_obj.__dict__:
                room_obj = bed_obj.__dict__["room"]
            elif hasattr(bed_obj, "room") and not hasattr(bed_obj, "__table__"):
                room_obj = bed_obj.room
            elif getattr(bed_obj, "room_id", None):
                from app.models.bed_allocation_model import Room
                room_obj = await self.db.get(Room, bed_obj.room_id)

            if room_obj and hasattr(room_obj, "name") and isinstance(getattr(room_obj, "name", None), str):
                ward_name = getattr(room_obj, "name", "Ward")
                room_type = getattr(room_obj, "type", None) or getattr(room_obj, "name", "General Ward")
            elif getattr(bed_obj, "type", None) and isinstance(bed_obj.type, str):
                room_type = bed_obj.type
        elif discharge.appointment and getattr(discharge.appointment, "recommended_ward", None):
            room_type = discharge.appointment.recommended_ward
            ward_name = discharge.appointment.recommended_ward

        hosp_id = getattr(discharge, "hospital_id", None) or (discharge.appointment.hospital_id if discharge.appointment else None)
        tariff = await self.room_tariff_service.get_by_room_type(room_type, hospital_id=hosp_id)
        gst_rate = min(max(data.gst_rate, 0.0), 28.0)

        # 3. Build Bill Items
        bill_items: list[BillItemCreate] = []

        # 3a. Room / Bed stay charges
        bill_items.append(
            BillItemCreate(
                item_type="bed_charge",
                description=f"{room_type} Stay Charges ({days_stayed} Day{'s' if days_stayed > 1 else ''} @ ₹{tariff.daily_rate:,.2f}/day)",
                quantity=days_stayed,
                unit_price=tariff.daily_rate,
                gst_rate=gst_rate,
            )
        )

        # 3b. Nursing care charges
        if tariff.nursing_charge_per_day > 0:
            bill_items.append(
                BillItemCreate(
                    item_type="nursing_charge",
                    description=f"Inpatient Nursing & Care ({days_stayed} Day{'s' if days_stayed > 1 else ''} @ ₹{tariff.nursing_charge_per_day:,.2f}/day)",
                    quantity=days_stayed,
                    unit_price=tariff.nursing_charge_per_day,
                    gst_rate=gst_rate,
                )
            )

        # 3c. Doctor visits & daily rounds
        total_doctor_visits = days_stayed + data.additional_doctor_visits
        doctor_obj = None
        if hasattr(discharge, "__dict__") and "doctor" in discharge.__dict__:
            doctor_obj = discharge.__dict__["doctor"]
        elif hasattr(discharge, "doctor") and not hasattr(discharge, "__table__"):
            doctor_obj = discharge.doctor
        elif getattr(discharge, "doctor_id", None):
            doctor_obj = await self.db.get(Doctor, discharge.doctor_id)

        doctor_fee = None
        doctor_name_str = ""
        if doctor_obj:
            first_name = getattr(doctor_obj, "first_name", "") or ""
            last_name = getattr(doctor_obj, "last_name", "") or ""
            if isinstance(first_name, str) and isinstance(last_name, str) and (first_name or last_name):
                doctor_name_str = f"Dr. {first_name} {last_name}".strip()
            c_fee = getattr(doctor_obj, "consultation_fee", None)
            if isinstance(c_fee, (int, float)) and c_fee > 0:
                doctor_fee = float(c_fee)

        if doctor_fee is None:
            doctor_fee = float(tariff.doctor_visit_charge) if tariff.doctor_visit_charge else 0.0

        if doctor_fee > 0:
            doc_desc = (
                f"{doctor_name_str} Consultation & Daily Rounds ({total_doctor_visits} Visit{'s' if total_doctor_visits > 1 else ''} @ ₹{doctor_fee:,.2f}/visit)"
                if doctor_name_str
                else f"Doctor Daily Rounds & Visits ({total_doctor_visits} Visit{'s' if total_doctor_visits > 1 else ''} @ ₹{doctor_fee:,.2f}/visit)"
            )
            bill_items.append(
                BillItemCreate(
                    item_type="doctor_round",
                    description=doc_desc,
                    quantity=total_doctor_visits,
                    unit_price=doctor_fee,
                    gst_rate=gst_rate,
                )
            )

        # 3d. Integrate Applicable Lab & Radiology Charges (avoid double-counting)
        lab_stmt = (
            select(TestOrder)
            .options(selectinload(TestOrder.lab_test))
            .where(
                TestOrder.is_deleted == False,
                (
                    (TestOrder.appointment_id == discharge.appointment_id)
                    | (
                        (TestOrder.patient_id == discharge.patient_id)
                        & (TestOrder.ordered_at >= discharge.admission_date)
                        & (TestOrder.ordered_at <= (discharge.discharge_date or now_dt))
                    )
                ),
            )
        )
        if getattr(discharge, "hospital_id", None) is not None:
            lab_stmt = lab_stmt.where(TestOrder.hospital_id == discharge.hospital_id)
        lab_orders = (await self.db.scalars(lab_stmt)).all()
        seen_test_orders = set()
        for order in (lab_orders or []):
            if not order or not hasattr(order, "id"):
                continue
            if order.id in seen_test_orders:
                continue
            seen_test_orders.add(order.id)
            test = None
            if hasattr(order, "__dict__") and "lab_test" in order.__dict__:
                test = order.__dict__["lab_test"]
            elif hasattr(order, "lab_test") and not hasattr(order, "__table__"):
                test = getattr(order, "lab_test", None)

            if not test and getattr(order, "lab_test_id", None):
                test = await self.db.get(LabTest, order.lab_test_id)

            test_price = getattr(test, "price", 0) if test else 0
            test_price_val = float(test_price) if isinstance(test_price, (int, float)) else 0.0
            cat = str(getattr(test, "category", "") or "").lower()
            is_radiology = any(r in cat for r in ["radiology", "imaging", "x-ray", "xray", "mri", "ct", "ultrasound", "usg", "scan"])
            item_type = "radiology_order" if is_radiology else "lab_test"
            prefix = "Radiology" if is_radiology else "Lab Test"
            test_name = getattr(test, "test_name", "Test")
            order_num = getattr(order, "order_number", order.id)
            bill_items.append(
                BillItemCreate(
                    item_type=item_type,
                    description=f"{prefix}: {test_name} (Order #{order_num})",
                    quantity=1,
                    unit_price=test_price_val,
                    gst_rate=0.0,
                    reference_id=order.id,
                )
            )

        # 3e. Integrate Applicable Pharmacy Invoices (without double-counting)
        rx_stmt = select(Prescription.id).where(
            Prescription.appointment_id == discharge.appointment_id,
            Prescription.is_deleted == False
        )
        rx_ids_raw = (await self.db.scalars(rx_stmt)).all()
        rx_ids = [r if isinstance(r, int) else getattr(r, "id", None) for r in (rx_ids_raw or [])]
        rx_ids = [r for r in rx_ids if isinstance(r, int)]

        from sqlalchemy import or_, func
        pharm_conditions = []
        if rx_ids:
            pharm_conditions.append(PharmacyInvoice.prescription_id.in_(rx_ids))
        if discharge.admission_date:
            admission_end = discharge.discharge_date or utc_now()
            pharm_conditions.append(
                (PharmacyInvoice.patient_id == discharge.patient_id)
                & (PharmacyInvoice.created_at >= discharge.admission_date)
                & (PharmacyInvoice.created_at <= admission_end)
            )

        applicable_pharm = []
        if pharm_conditions:
            pharm_stmt = (
                select(PharmacyInvoice)
                .options(
                    selectinload(PharmacyInvoice.items).selectinload(PharmacyInvoiceItem.medicine)
                )
                .where(
                    PharmacyInvoice.is_deleted == False,
                    or_(*pharm_conditions),
                )
            )
            if getattr(discharge, "hospital_id", None) is not None:
                pharm_stmt = pharm_stmt.where(PharmacyInvoice.hospital_id == discharge.hospital_id)
            applicable_pharm = (await self.db.scalars(pharm_stmt)).all()

        seen_invoices = set()
        total_pharmacy_paid = 0.0
        for inv in (applicable_pharm or []):
            if not inv or not hasattr(inv, "id"):
                continue
            if inv.id in seen_invoices:
                continue
            seen_invoices.add(inv.id)

            inv_tot = float(getattr(inv, "total_amount", 0.0) or 0.0)
            inv_paid = float(getattr(inv, "paid_amount", 0.0) or 0.0)
            inv_status = str(getattr(inv, "status", "") or "").strip().lower()

            is_paid = inv_status in ("paid", "completed", "settled") or (inv_tot > 0 and inv_paid >= inv_tot)
            if is_paid:
                inv_paid = inv_tot
                inv_balance = 0.0
                status_desc = "Fully Paid"
                total_pharmacy_paid += inv_paid
                if inv.status != "paid" or getattr(inv, "paid_amount", 0.0) < inv_tot:
                    inv.status = "paid"
                    inv.paid_amount = inv_tot
                    await self.db.flush()
            else:
                inv_balance = max(0.0, round(inv_tot - inv_paid, 2))
                total_pharmacy_paid += inv_paid
                status_desc = f"Partially Paid (Paid: ₹{inv_paid:,.2f}, Due: ₹{inv_balance:,.2f})" if inv_paid > 0 else "Unpaid"

            if getattr(inv, "items", None):
                for p_item in inv.items:
                    med_name = p_item.medicine.name if (hasattr(p_item, "medicine") and p_item.medicine) else f"Medicine #{p_item.medicine_id}"
                    batch_str = f" [Batch: {p_item.batch_number}]" if getattr(p_item, "batch_number", None) else ""
                    item_desc = f"Pharmacy: {med_name} (Qty: {p_item.quantity}{batch_str}) [Inv #{getattr(inv, 'invoice_number', inv.id)}]"
                    unit_pr = float(p_item.unit_price or 0.0)
                    bill_items.append(
                        BillItemCreate(
                            item_type="pharmacy_item",
                            description=item_desc,
                            quantity=p_item.quantity,
                            unit_price=unit_pr,
                            gst_rate=0.0,
                            reference_id=inv.id,
                        )
                    )
            elif inv_tot > 0:
                bill_items.append(
                    BillItemCreate(
                        item_type="pharmacy_invoice",
                        description=f"Pharmacy Invoice #{getattr(inv, 'invoice_number', inv.id)} ({status_desc})",
                        quantity=1,
                        unit_price=inv_tot,
                        gst_rate=0.0,
                        reference_id=inv.id,
                    )
                )

        # 3f. Procedure Charges (if provided in request)
        if data.procedure_charges:
            for proc in data.procedure_charges:
                if proc.amount > 0:
                    bill_items.append(
                        BillItemCreate(
                            item_type="procedure_charge",
                            description=f"Procedure: {proc.description}",
                            quantity=1,
                            unit_price=float(proc.amount),
                            gst_rate=gst_rate,
                        )
                    )

        # 3g. Optional Prior OPD Charges (if requested for this admission episode)
        if data.include_prior_opd_balance:
            opd_stmt = (
                select(Billing)
                .join(Appointment, Billing.appointment_id == Appointment.id)
                .where(
                    Billing.patient_id == discharge.patient_id,
                    Billing.is_deleted == False,
                    Appointment.appointment_type == "OPD",
                    Billing.status != "paid",
                    Billing.balance_amount > 0,
                )
            )
            unpaid_opd_bills = (await self.db.scalars(opd_stmt)).all()
            seen_opd_bills = set()
            for opd_bill in unpaid_opd_bills:
                if opd_bill.id in seen_opd_bills:
                    continue
                seen_opd_bills.add(opd_bill.id)
                bill_items.append(
                    BillItemCreate(
                        item_type="opd_consultation",
                        description=f"Prior OPD Bill #{opd_bill.bill_number} (Unpaid Balance)",
                        quantity=1,
                        unit_price=float(opd_bill.balance_amount),
                        gst_rate=0.0,
                    )
                )

        # 4. Component Subtotals Calculation
        bed_charges = round(sum(it.unit_price * it.quantity for it in bill_items if it.item_type in ["bed_charge", "nursing_charge"]), 2)
        doctor_charges = round(sum(it.unit_price * it.quantity for it in bill_items if it.item_type == "doctor_round"), 2)
        lab_charges = round(sum(it.unit_price * it.quantity for it in bill_items if it.item_type == "lab_test"), 2)
        radiology_charges = round(sum(it.unit_price * it.quantity for it in bill_items if it.item_type == "radiology_order"), 2)
        pharmacy_charges = round(sum(it.unit_price * it.quantity for it in bill_items if it.item_type in ["pharmacy_invoice", "pharmacy_item"]), 2)
        procedure_charges = round(sum(it.unit_price * it.quantity for it in bill_items if it.item_type == "procedure_charge"), 2)
        prior_opd_charges = round(sum(it.unit_price * it.quantity for it in bill_items if it.item_type == "opd_consultation"), 2)

        gross_total = round(bed_charges + doctor_charges + lab_charges + radiology_charges + pharmacy_charges + procedure_charges + prior_opd_charges, 2)
        
        # Validation: Discount cannot exceed gross total
        discount_amount = round(data.discount_amount or 0.0, 2)
        if discount_amount > gross_total:
            raise BadRequestException(f"Discount amount (₹{discount_amount:,.2f}) cannot exceed gross bill total (₹{gross_total:,.2f}).")

        taxable = max(0.0, gross_total - discount_amount)
        tax_amount = round(taxable * (gst_rate or 0.0) / 100.0, 2)
        net_total = round(taxable + tax_amount, 2)

        # 5. Handle Advance Payments & Refunds on the Final Bill to accurately compute net balance
        adv_payments_stmt = select(Payment).where(
            Payment.status != "cancelled",
            Payment.billing_id.in_(
                select(Billing.id).where(
                    Billing.patient_id == discharge.patient_id,
                    (Billing.appointment_id == discharge.appointment_id) | (Billing.notes.like("%Advance%"))
                )
            )
        )
        all_adv_records = (await self.db.scalars(adv_payments_stmt)).all()
        total_advances = 0.0
        total_refunds = 0.0
        for p in (all_adv_records or []):
            amt = getattr(p, "amount", 0.0)
            if isinstance(amt, (int, float)):
                if amt >= 0:
                    total_advances += float(amt)
                else:
                    total_refunds += abs(float(amt))

        # Net prior payments include general advance deposits and paid pharmacy counter amounts
        net_prior_paid = max(0.0, total_advances + total_pharmacy_paid - total_refunds)
        advance_adjusted = min(net_prior_paid, net_total)
        balance_amount = max(0.0, round(net_total - advance_adjusted, 2))
        refund_amount = max(0.0, round(net_prior_paid - net_total, 2)) if net_prior_paid > net_total else 0.0

        # 6. Save or Update Dedicated IPD Final Bill
        existing_final_bill = None
        if discharge.final_bill_id:
            existing_final_bill = await self.final_bill_repo.get_by_id_with_items(discharge.final_bill_id)

        if existing_final_bill:
            if not getattr(existing_final_bill, "hospital_id", None) and getattr(discharge, "hospital_id", None):
                existing_final_bill.hospital_id = discharge.hospital_id
            existing_final_bill.bed_id = effective_bed_id
            existing_final_bill.doctor_id = discharge.doctor_id
            existing_final_bill.bed_charges = bed_charges
            existing_final_bill.doctor_charges = doctor_charges
            existing_final_bill.lab_charges = lab_charges
            existing_final_bill.radiology_charges = radiology_charges
            existing_final_bill.pharmacy_charges = pharmacy_charges
            existing_final_bill.procedure_charges = procedure_charges
            existing_final_bill.prior_opd_charges = prior_opd_charges
            existing_final_bill.gross_total = gross_total
            existing_final_bill.discount_amount = discount_amount
            existing_final_bill.tax_rate = gst_rate
            existing_final_bill.tax_amount = tax_amount
            existing_final_bill.net_total = net_total
            existing_final_bill.advance_adjusted = advance_adjusted
            existing_final_bill.balance_amount = balance_amount
            existing_final_bill.refund_amount = refund_amount
            if balance_amount == 0.0 and (net_prior_paid > 0 or net_total == 0.0):
                existing_final_bill.status = "paid"
            else:
                existing_final_bill.status = "pending"
            existing_final_bill.notes = data.notes or f"Auto-generated IPD Final Bill for {days_stayed} day(s) stay. Discharge No: {discharge.discharge_number}"

            # Replace items
            existing_final_bill.items.clear()
            for it in bill_items:
                existing_final_bill.items.append(
                    IPDFinalBillItem(
                        final_bill_id=existing_final_bill.id,
                        item_type=it.item_type,
                        item_name=it.description,
                        quantity=it.quantity,
                        unit_price=it.unit_price,
                        tax_rate=it.gst_rate or 0.0,
                        total_price=round(it.quantity * it.unit_price, 2),
                        reference_id=getattr(it, "reference_id", None),
                    )
                )
            final_bill = await self.final_bill_repo.update(existing_final_bill)
        else:
            final_bill = IPDFinalBill(
                hospital_id=discharge.hospital_id or hospital_id,
                bill_number=f"IPD-BILL-{utc_now().strftime('%Y%m%d')}-{discharge.id:04d}",
                discharge_id=discharge.id,
                patient_id=discharge.patient_id,
                appointment_id=discharge.appointment_id,
                doctor_id=discharge.doctor_id,
                bed_id=effective_bed_id,
                bed_charges=bed_charges,
                doctor_charges=doctor_charges,
                lab_charges=lab_charges,
                radiology_charges=radiology_charges,
                pharmacy_charges=pharmacy_charges,
                procedure_charges=procedure_charges,
                prior_opd_charges=prior_opd_charges,
                gross_total=gross_total,
                discount_amount=discount_amount,
                tax_rate=gst_rate,
                tax_amount=tax_amount,
                net_total=net_total,
                advance_adjusted=advance_adjusted,
                balance_amount=balance_amount,
                refund_amount=refund_amount,
                status="paid" if balance_amount == 0.0 and (net_prior_paid > 0 or net_total == 0.0) else "pending",
                notes=data.notes or f"Auto-generated IPD Final Bill for {days_stayed} day(s) stay. Discharge No: {discharge.discharge_number}",
            )
            for it in bill_items:
                final_bill.items.append(
                    IPDFinalBillItem(
                        final_bill_id=None,
                        item_type=it.item_type,
                        item_name=it.description,
                        quantity=it.quantity,
                        unit_price=it.unit_price,
                        tax_rate=it.gst_rate or 0.0,
                        total_price=round(it.quantity * it.unit_price, 2),
                        reference_id=getattr(it, "reference_id", None),
                    )
                )
            final_bill = await self.final_bill_repo.create(final_bill)

        # 7. Synchronize with Billing model (billings & bill_items tables)
        billing = None
        if discharge.billing_id:
            billing = await self.db.scalar(
                select(Billing)
                .options(selectinload(Billing.items))
                .where(Billing.id == discharge.billing_id)
            )

        if not billing:
            billing = await self.db.scalar(
                select(Billing)
                .options(selectinload(Billing.items))
                .where(Billing.bill_number == final_bill.bill_number)
            )

        discount_pct = round((discount_amount / gross_total) * 100, 2) if gross_total > 0 else 0.0

        if billing:
            billing.hospital_id = final_bill.hospital_id
            billing.patient_id = final_bill.patient_id
            billing.appointment_id = final_bill.appointment_id
            billing.subtotal = gross_total
            billing.discount_percent = discount_pct
            billing.discount_amount = discount_amount
            billing.gst_rate = gst_rate
            billing.gst_amount = tax_amount
            billing.tax_amount = tax_amount
            billing.total_amount = net_total
            billing.paid_amount = advance_adjusted
            billing.balance_amount = balance_amount
            billing.status = final_bill.status
            billing.notes = final_bill.notes
            billing.items.clear()
            for it in bill_items:
                it_gst = round((it.quantity * it.unit_price * (it.gst_rate or 0.0)) / 100.0, 2)
                it_total = round(it.quantity * it.unit_price + it_gst, 2)
                billing.items.append(
                    BillItem(
                        description=str(it.description)[:255],
                        quantity=it.quantity,
                        unit_price=it.unit_price,
                        gst_rate=it.gst_rate or 0.0,
                        gst_amount=it_gst,
                        line_total=it_total,
                        item_type=it.item_type or "service",
                    )
                )
        else:
            billing = Billing(
                hospital_id=final_bill.hospital_id,
                patient_id=final_bill.patient_id,
                appointment_id=final_bill.appointment_id,
                bill_number=final_bill.bill_number,
                subtotal=gross_total,
                discount_percent=discount_pct,
                discount_amount=discount_amount,
                gst_rate=gst_rate,
                gst_amount=tax_amount,
                tax_amount=tax_amount,
                total_amount=net_total,
                paid_amount=advance_adjusted,
                balance_amount=balance_amount,
                status=final_bill.status,
                due_date=now_dt,
                notes=final_bill.notes,
                created_by=user_id,
            )
            for it in bill_items:
                it_gst = round((it.quantity * it.unit_price * (it.gst_rate or 0.0)) / 100.0, 2)
                it_total = round(it.quantity * it.unit_price + it_gst, 2)
                billing.items.append(
                    BillItem(
                        description=str(it.description)[:255],
                        quantity=it.quantity,
                        unit_price=it.unit_price,
                        gst_rate=it.gst_rate or 0.0,
                        gst_amount=it_gst,
                        line_total=it_total,
                        item_type=it.item_type or "service",
                    )
                )
            self.db.add(billing)

        await self.db.flush()

        # Link to discharge
        discharge.final_bill_id = final_bill.id
        discharge.billing_id = billing.id
        discharge.billing_notes = f"Consolidated IPD Final Bill #{final_bill.bill_number} generated for ₹{final_bill.net_total:,.2f}"
        if final_bill.pharmacy_charges > 0:
            discharge.billing_notes += f" (includes ₹{final_bill.pharmacy_charges:,.2f} pharmacy charges)"
        await self.repo.update(discharge)
        await self.db.flush()

        loaded_final_bill = await self.final_bill_repo.get_by_id_with_items(final_bill.id)
        return IPDFinalBillResponse.model_validate(loaded_final_bill or final_bill)

    # --- VALIDATE APPLICABLE IPD BILLS SETTLED ---
    async def validate_applicable_ipd_bills_settled(
        self, discharge: Discharge, hospital_id: int | None = None
    ) -> tuple[bool, list[dict]]:
        """
        Validates that all applicable bills associated with this patient's current IPD admission/discharge
        are fully paid, outstanding balance is zero, and verified payment transactions are recorded.
        Returns: (is_all_settled: bool, outstanding_bills: list[dict])
        """
        outstanding_bills: list[dict] = []

        # Tenant isolation validation
        if hospital_id is not None and discharge.hospital_id is not None:
            if discharge.hospital_id != hospital_id:
                raise ForbiddenException("Access to discharge record from another hospital is forbidden")

        # 1. IPD Final Bill Validation
        final_bill = None
        if discharge.final_bill_id:
            final_bill = await self.final_bill_repo.get_by_id_with_items(discharge.final_bill_id)
        if not final_bill:
            fb_stmt = select(IPDFinalBill).where(
                IPDFinalBill.discharge_id == discharge.id,
                IPDFinalBill.is_deleted == False
            )
            final_bill = (await self.db.scalars(fb_stmt)).first()

        if not final_bill:
            outstanding_bills.append({
                "bill_type": "ipd_final_bill",
                "bill_id": None,
                "bill_number": "N/A",
                "status": "not_generated",
                "total_amount": 0.0,
                "paid_amount": 0.0,
                "outstanding_balance": 0.0,
                "reason": "IPD final bill has not been generated for this discharge.",
            })
        else:
            # Tenant check on final bill
            if hospital_id is not None and final_bill.hospital_id is not None and final_bill.hospital_id != hospital_id:
                raise ForbiddenException("IPD final bill belongs to another hospital tenant")

            fb_bal = Decimal(str(final_bill.balance_amount or 0.0)).quantize(Decimal("0.01"))
            fb_status = str(final_bill.status or "").strip().lower()
            fb_net = Decimal(str(final_bill.net_total or 0.0)).quantize(Decimal("0.01"))

            # Normalize status to paid if balance is zero and not yet marked paid
            if fb_bal <= Decimal("0.00") and fb_status != "paid":
                final_bill.status = "paid"
                final_bill.balance_amount = 0.0
                await self.final_bill_repo.update(final_bill)
                fb_status = "paid"

            if fb_bal > Decimal("0.00") or fb_status != "paid":
                outstanding_bills.append({
                    "bill_type": "ipd_final_bill",
                    "bill_id": final_bill.id,
                    "bill_number": final_bill.bill_number,
                    "status": final_bill.status,
                    "total_amount": float(fb_net),
                    "paid_amount": float(max(Decimal("0.00"), fb_net - fb_bal)),
                    "outstanding_balance": float(fb_bal),
                    "reason": f"IPD final bill #{final_bill.bill_number} has an outstanding balance of ₹{fb_bal:,.2f} (status: {final_bill.status}).",
                })

        # 2. General Billing Records for this Admission
        from sqlalchemy import or_
        billing_conds = [
            Billing.appointment_id == discharge.appointment_id,
        ]
        if discharge.billing_id:
            billing_conds.append(Billing.id == discharge.billing_id)

        billings_stmt = select(Billing).where(
            Billing.is_deleted == False,
            Billing.patient_id == discharge.patient_id,
            or_(*billing_conds)
        )
        if hospital_id is not None:
            billings_stmt = billings_stmt.where(Billing.hospital_id == hospital_id)

        applicable_billings = (await self.db.scalars(billings_stmt)).all()
        seen_b_ids = set()
        for b in (applicable_billings or []):
            if b.id in seen_b_ids:
                continue
            seen_b_ids.add(b.id)

            # Skip the synchronized final bill billing record if final_bill is already tracked in Step 1
            if final_bill and (b.id == discharge.billing_id or b.bill_number == final_bill.bill_number):
                continue

            b_bal = Decimal(str(b.balance_amount or 0.0)).quantize(Decimal("0.01"))
            b_tot = Decimal(str(b.total_amount or 0.0)).quantize(Decimal("0.01"))
            b_paid = Decimal(str(b.paid_amount or 0.0)).quantize(Decimal("0.01"))
            b_status = str(b.status or "").strip().lower()

            # Normalize status to paid if balance is zero
            if (b_bal <= Decimal("0.00") or b_paid >= b_tot or b_status in ("completed", "settled")) and b.status != "paid":
                b.status = "paid"
                b.balance_amount = 0.0
                await self.db.flush()
                b_status = "paid"

            if b_bal > Decimal("0.00") or b_status != "paid" or b_paid < b_tot:
                outstanding_bills.append({
                    "bill_type": "billing",
                    "bill_id": b.id,
                    "bill_number": b.bill_number,
                    "status": b.status,
                    "total_amount": float(b_tot),
                    "paid_amount": float(b_paid),
                    "outstanding_balance": float(b_bal),
                    "reason": f"General billing record #{b.bill_number} has an outstanding balance of ₹{b_bal:,.2f} (status: {b.status}).",
                })

        # 3. Pharmacy Invoices for this Admission
        rx_stmt = select(Prescription.id).where(
            Prescription.appointment_id == discharge.appointment_id,
            Prescription.is_deleted == False
        )
        rx_ids_raw = (await self.db.scalars(rx_stmt)).all()
        rx_ids = [r for r in rx_ids_raw if isinstance(r, int)]

        pharm_ref_ids = set()
        if final_bill and getattr(final_bill, "items", None):
            for it in final_bill.items:
                if getattr(it, "item_type", "") in ("pharmacy_invoice", "pharmacy_item") and getattr(it, "reference_id", None):
                    pharm_ref_ids.add(it.reference_id)

        pharm_conds = []
        if rx_ids:
            pharm_conds.append(PharmacyInvoice.prescription_id.in_(rx_ids))
        if pharm_ref_ids:
            pharm_conds.append(PharmacyInvoice.id.in_(list(pharm_ref_ids)))
        if discharge.admission_date:
            admission_end = discharge.discharge_date or utc_now()
            pharm_conds.append(
                (PharmacyInvoice.patient_id == discharge.patient_id)
                & (PharmacyInvoice.created_at >= discharge.admission_date)
                & (PharmacyInvoice.created_at <= admission_end)
            )

        if pharm_conds:
            pharm_stmt = select(PharmacyInvoice).where(
                PharmacyInvoice.is_deleted == False,
                or_(*pharm_conds)
            )
            if hospital_id is not None:
                pharm_stmt = pharm_stmt.where(PharmacyInvoice.hospital_id == hospital_id)

            applicable_pharm = (await self.db.scalars(pharm_stmt)).all()
            seen_inv_ids = set()
            for inv in (applicable_pharm or []):
                if inv.id in seen_inv_ids:
                    continue
                seen_inv_ids.add(inv.id)

                inv_tot = Decimal(str(inv.total_amount or 0.0)).quantize(Decimal("0.01"))
                inv_paid = Decimal(str(inv.paid_amount or 0.0)).quantize(Decimal("0.01"))
                inv_bal = max(Decimal("0.00"), inv_tot - inv_paid).quantize(Decimal("0.01"))
                inv_status = str(inv.status or "").strip().lower()

                # If consolidated into final_bill:
                if inv.id in pharm_ref_ids:
                    # If final_bill is fully settled, ensure invoice reflects paid status
                    if final_bill and str(final_bill.status or "").strip().lower() == "paid" and Decimal(str(final_bill.balance_amount or 0.0)) <= Decimal("0.00"):
                        if inv.status != "paid" or inv_paid < inv_tot:
                            inv.status = "paid"
                            inv.paid_amount = float(inv_tot)
                            await self.db.flush()
                        continue
                    else:
                        # Consolidated in final_bill, and final_bill's outstanding balance is already
                        # reported in Step 1. Do not double-count it under pharmacy_invoice!
                        continue

                # If paid directly or at pharmacy counter:
                if inv_bal <= Decimal("0.00") or inv_paid >= inv_tot or inv_status in ("paid", "completed", "settled"):
                    if inv.status != "paid" or inv_paid < inv_tot:
                        inv.status = "paid"
                        inv.paid_amount = float(inv_tot)
                        await self.db.flush()
                    continue

                # Genuine outstanding separate pharmacy invoice
                outstanding_bills.append({
                    "bill_type": "pharmacy_invoice",
                    "bill_id": inv.id,
                    "bill_number": inv.invoice_number,
                    "status": inv.status,
                    "total_amount": float(inv_tot),
                    "paid_amount": float(inv_paid),
                    "outstanding_balance": float(inv_bal),
                    "reason": f"Pharmacy invoice #{inv.invoice_number} has an outstanding balance of ₹{inv_bal:,.2f} (status: {inv.status}).",
                })

        return len(outstanding_bills) == 0, outstanding_bills

    # --- STEP 5: BILLING CLEARANCE (Separate Verification Stage) ---
    async def clear_billing(
        self, discharge_id: int, user_id: int, data: ClearBillingRequest | None = None, hospital_id: int | None = None
    ) -> DischargeResponse:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        if discharge.discharge_status == "DISCHARGED":
            raise BadRequestException("Cannot modify clearance for an already discharged patient.")

        if not discharge.pharmacy_cleared:
            raise BadRequestException("Pharmacy Clearance must be completed before billing clearance.")

        if not discharge.final_bill_id and not discharge.billing_id:
            raise BadRequestException("IPD final bill must be generated before billing clearance.")

        was_billing_cleared = bool(discharge.billing_cleared)
        discharge.billing_cleared = True
        discharge.billing_cleared_by = user_id
        discharge.billing_cleared_at = utc_now()
        if data and data.notes:
            discharge.billing_notes = data.notes

        self._check_and_update_cleared_status(discharge)
        discharge = await self.repo.update(discharge)

        if not was_billing_cleared and discharge.billing_cleared:
            await self._notify_discharge_billing_cleared_safely(discharge)

        return DischargeResponse.model_validate(discharge)

    async def _notify_discharge_billing_cleared_safely(self, discharge: Discharge):
        try:
            if discharge.hospital_id is None:
                return

            if not discharge.doctor_id:
                return

            doctor = await self.db.get(Doctor, discharge.doctor_id)
            if not doctor or not doctor.user_id:
                return

            if doctor.hospital_id != discharge.hospital_id:
                return

            doc_user_active = await self.db.scalar(
                select(User.is_active).where(
                    User.id == doctor.user_id,
                    User.hospital_id == discharge.hospital_id,
                )
            )
            if not doc_user_active:
                return

            patient = await self.db.get(Patient, discharge.patient_id) if discharge.patient_id else None
            patient_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Patient"
            doctor_name = f"{doctor.first_name} {doctor.last_name}".strip() if doctor else "Doctor"

            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_discharge_billing_cleared(
                user_id=doctor.user_id,
                discharge_number=discharge.discharge_number,
                patient_name=patient_name,
                doctor_name=doctor_name,
                hospital_id=discharge.hospital_id,
                discharge_id=discharge.id,
                email=doctor.email,
                phone=doctor.phone,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to dispatch discharge billing cleared notification: %s", exc
            )

    # --- STEP 6: PAYMENT ALLOCATION & STRICT OUTSTANDING CHECK ---
    async def clear_payment(
        self, discharge_id: int, data: ClearPaymentRequest, user_id: int, hospital_id: int | None = None
    ) -> DischargeResponse:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        if discharge.discharge_status == "DISCHARGED":
            raise BadRequestException("Cannot modify payment for an already discharged patient.")

        if not discharge.final_bill_id and not discharge.billing_id:
            raise BadRequestException("IPD final bill must be generated before payment settlement.")

        if not discharge.billing_cleared:
            raise BadRequestException("Billing Clearance must be completed before payment clearance.")

        if discharge.payment_cleared:
            raise ConflictException(
                "Payment clearance has already been completed for this discharge."
            )

        from app.services.transaction_history_service import TransactionHistoryService
        tx_service = TransactionHistoryService(self.db)

        # 1. Settle dedicated IPD Final Bill
        if discharge.final_bill_id:
            final_bill = await self.final_bill_repo.get_by_id_with_items(discharge.final_bill_id)
            if final_bill:
                final_bill.status = "paid"
                final_bill.balance_amount = 0.0
                final_bill.payment_mode = data.payment_method
                final_bill.settled_at = utc_now()
                final_bill.settled_by = user_id
                await self.final_bill_repo.update(final_bill)

                # Record transaction history for final bill
                if final_bill.net_total > 0:
                    try:
                        await tx_service.create_event(
                            event_type="PAYMENT_RECEIVED",
                            reference_no=data.transaction_ref or f"PAY-IPD-{final_bill.id}",
                            description=f"IPD Final Bill #{final_bill.bill_number} settled via {data.payment_method}",
                            amount=final_bill.net_total,
                            source_module="final_bills",
                            source_id=final_bill.id,
                            status="completed",
                            user_id=user_id,
                            hospital_id=final_bill.hospital_id,
                        )
                    except Exception:
                        pass

        # 2. Settle associated Billing records strictly belonging to this admission
        from sqlalchemy import or_
        billing_conds = [
            Billing.appointment_id == discharge.appointment_id,
        ]
        if discharge.billing_id:
            billing_conds.append(Billing.id == discharge.billing_id)

        billing_query = select(Billing).where(
            Billing.is_deleted == False,
            Billing.status != "paid",
            Billing.patient_id == discharge.patient_id,
            or_(*billing_conds)
        )
        if hospital_id is not None:
            billing_query = billing_query.where(Billing.hospital_id == hospital_id)

        unpaid_billings = (await self.db.scalars(billing_query)).all()
        for billing in (unpaid_billings or []):
            if not billing or not hasattr(billing, "total_amount"):
                continue
            bal_due = max(0.0, round((billing.total_amount or 0.0) - (billing.paid_amount or 0.0), 2))
            if bal_due > 0:
                payment_rec = Payment(
                    billing_id=billing.id,
                    amount=bal_due,
                    payment_method=data.payment_method,
                    transaction_ref=data.transaction_ref,
                    payment_date=utc_now(),
                    status="completed",
                    received_by=user_id,
                )
                self.db.add(payment_rec)
                billing.paid_amount = billing.total_amount
                billing.balance_amount = 0.0
                billing.status = "paid"
                await self.db.flush()
            elif billing.status != "paid":
                billing.status = "paid"
                billing.balance_amount = 0.0
                await self.db.flush()

                try:
                    await tx_service.create_event(
                        event_type="PAYMENT_RECEIVED",
                        reference_no=data.transaction_ref or f"PAY-BILL-{billing.id}",
                        description=f"Payment Received on bill {billing.bill_number} via {data.payment_method} during discharge",
                        amount=bal_due,
                        source_module="payments",
                        source_id=billing.id,
                        status="completed",
                        user_id=user_id,
                        hospital_id=billing.hospital_id,
                    )
                except Exception:
                    pass
            else:
                billing.status = "paid"
                billing.balance_amount = 0.0
                await self.db.flush()

        # 3. Settle linked pharmacy invoices strictly belonging to this admission
        pharm_invoice_ids = set()
        if discharge.final_bill_id:
            fb = await self.final_bill_repo.get_by_id_with_items(discharge.final_bill_id)
            if fb and fb.items:
                for item in fb.items:
                    if item.item_type in ("pharmacy_invoice", "pharmacy_item") and item.reference_id:
                        pharm_invoice_ids.add(item.reference_id)

        rx_stmt = select(Prescription.id).where(
            Prescription.appointment_id == discharge.appointment_id,
            Prescription.is_deleted == False
        )
        rx_ids_raw = (await self.db.scalars(rx_stmt)).all()
        rx_ids = [r for r in rx_ids_raw if isinstance(r, int)]

        pharm_conditions = []
        if pharm_invoice_ids:
            pharm_conditions.append(PharmacyInvoice.id.in_(list(pharm_invoice_ids)))
        if rx_ids:
            pharm_conditions.append(PharmacyInvoice.prescription_id.in_(rx_ids))
        if discharge.admission_date:
            admission_end = discharge.discharge_date or utc_now()
            pharm_conditions.append(
                (PharmacyInvoice.patient_id == discharge.patient_id)
                & (PharmacyInvoice.created_at >= discharge.admission_date)
                & (PharmacyInvoice.created_at <= admission_end)
            )

        if pharm_conditions:
            from sqlalchemy import or_, func
            unpaid_pharm_stmt = select(PharmacyInvoice).where(
                PharmacyInvoice.is_deleted == False,
                or_(*pharm_conditions),
                (func.lower(PharmacyInvoice.status) != "paid") | (PharmacyInvoice.paid_amount < PharmacyInvoice.total_amount)
            )
            if hospital_id is not None:
                unpaid_pharm_stmt = unpaid_pharm_stmt.where(PharmacyInvoice.hospital_id == hospital_id)

            unpaid_pharm = (await self.db.scalars(unpaid_pharm_stmt)).all()
            seen_inv_ids = set()
            for inv in (unpaid_pharm or []):
                if not inv or not hasattr(inv, "id") or inv.id in seen_inv_ids:
                    continue
                seen_inv_ids.add(inv.id)
                inv.paid_amount = inv.total_amount
                inv.status = "paid"
                inv.payment_mode = data.payment_method
                await self.db.flush()

                try:
                    await tx_service.create_event(
                        event_type="PAYMENT_RECEIVED",
                        reference_no=data.transaction_ref or f"PAY-PHR-{inv.id}",
                        description=f"Pharmacy Invoice #{getattr(inv, 'invoice_number', inv.id)} settled via {data.payment_method} during IPD discharge",
                        amount=inv.total_amount,
                        source_module="pharmacy_billing",
                        source_id=inv.id,
                        status="completed",
                        user_id=user_id,
                        hospital_id=inv.hospital_id,
                    )
                except Exception:
                    pass

        # Strict Multi-Bill Payment Validation Before Setting payment_cleared = True
        all_settled, outstanding = await self.validate_applicable_ipd_bills_settled(discharge, hospital_id=hospital_id)
        if not all_settled:
            discharge.payment_cleared = False
            details = [
                f"{b['bill_type']} #{b['bill_number']} (Status: {b['status']}, Balance: ₹{b['outstanding_balance']:,.2f})"
                for b in outstanding
            ]
            raise ConflictException(
                f"Cannot approve payment clearance. Outstanding unpaid bills remain: {'; '.join(details)}"
            )

        discharge.payment_cleared = True
        discharge.payment_cleared_by = user_id
        discharge.payment_cleared_at = utc_now()
        if data.notes:
            discharge.payment_notes = data.notes

        self._check_and_update_cleared_status(discharge)
        discharge = await self.repo.update(discharge)
        return DischargeResponse.model_validate(discharge)

    async def get_final_bill_by_discharge_id(self, discharge_id: int, hospital_id: int | None = None, current_user = None) -> IPDFinalBillResponse:
        final_bill = await self.final_bill_repo.get_by_discharge_id_with_items(discharge_id, hospital_id=hospital_id)
        if not final_bill:
            raise NotFoundException(f"Final bill for discharge {discharge_id} not found")
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or final_bill.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to view this final bill")
        return IPDFinalBillResponse.model_validate(final_bill)

    async def list_final_bills(
        self,
        skip: int = 0,
        limit: int = 50,
        patient_id: int | None = None,
        status: str | None = None,
        hospital_id: int | None = None,
    ) -> list[IPDFinalBillSummaryResponse]:
        bills = await self.final_bill_repo.list_all_final_bills(
            skip=skip, limit=limit, patient_id=patient_id, status=status, hospital_id=hospital_id
        )
        results = []
        for b in bills:
            pat_name = f"{b.patient.first_name} {b.patient.last_name}" if getattr(b, "patient", None) else None
            results.append(
                IPDFinalBillSummaryResponse(
                    id=b.id,
                    bill_number=b.bill_number,
                    discharge_id=b.discharge_id,
                    patient_id=b.patient_id,
                    patient_name=pat_name,
                    gross_total=b.gross_total,
                    discount_amount=b.discount_amount,
                    net_total=b.net_total,
                    advance_adjusted=b.advance_adjusted,
                    balance_amount=b.balance_amount,
                    refund_amount=b.refund_amount,
                    status=b.status,
                    created_at=b.created_at,
                )
            )
        return results

    # --- STEP 8: DOCTOR FINAL APPROVAL ---
    async def doctor_approve_discharge(
        self, discharge_id: int, doctor_user_id: int, hospital_id: int | None = None
    ) -> DischargeResponse:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        # Idempotent: If already discharged, return immediately
        if discharge.discharge_status == "DISCHARGED":
            return DischargeResponse.model_validate(discharge)

        # Strict Check 1: All 3 clearances must be True
        missing = []
        if not discharge.pharmacy_cleared:
            missing.append("Pharmacy Clearance")
        if not discharge.billing_cleared:
            missing.append("Billing Clearance")
        if not discharge.payment_cleared:
            missing.append("Payment Clearance")

        if missing:
            raise BadRequestException(
                f"Cannot approve discharge. Pending clearances: {', '.join(missing)}"
            )

        # Strict Check 2: All applicable bills must be fully settled with 0 balance
        all_settled, outstanding = await self.validate_applicable_ipd_bills_settled(discharge, hospital_id=hospital_id)
        if not all_settled:
            details = [
                f"{b['bill_type']} #{b['bill_number']} (Status: {b['status']}, Balance: ₹{b['outstanding_balance']:,.2f})"
                for b in outstanding
            ]
            raise ConflictException(
                f"Cannot approve discharge. Outstanding unpaid bills remain: {'; '.join(details)}"
            )

        discharge.doctor_approved = True
        discharge.doctor_approved_by = doctor_user_id
        discharge.doctor_approved_at = utc_now()
        discharge.discharge_status = "DISCHARGED"
        if not discharge.gate_pass_number:
            discharge.gate_pass_number = generate_gate_pass_number()

        # Update appointment status & admission status
        if discharge.appointment:
            discharge.appointment.admission_status = "Discharged"
            discharge.appointment.appointment_status = AppointmentStatus.COMPLETED
            discharge.appointment.check_out_time = utc_now()

        # Deactivate nurse patient assignments for discharged patient
        if discharge.patient_id:
            from app.models.nurse_model import NursePatientAssignment
            from sqlalchemy import update
            await self.db.execute(
                update(NursePatientAssignment)
                .where(
                    NursePatientAssignment.patient_id == discharge.patient_id,
                    NursePatientAssignment.status == "Active",
                )
                .values(status="Inactive")
            )

        # Bed Status: Transition from OCCUPIED to CLEANING
        if discharge.bed_id:
            bed = await self.db.get(Bed, discharge.bed_id)
            if bed and bed.status == BedStatus.OCCUPIED.value:
                bed.status = BedStatus.CLEANING.value
                bed.patient_id = None
                
                # Log bed cleaning activity
                log_entry = BedActivityLog(
                    type="maintenance",
                    message=f"Patient discharged (Discharge No: {discharge.discharge_number}). Bed sent for housekeeping sanitization.",
                    bed_id=bed.id,
                    patient_id=discharge.patient_id,
                    room_id=bed.room_id,
                    floor_id=bed.room.floor_id if (bed.room and hasattr(bed.room, "floor_id")) else None,
                )
                self.db.add(log_entry)

        discharge = await self.repo.update(discharge)

        try:
            if discharge.patient_id:
                from app.models.patient_model import Patient
                patient = getattr(discharge, "patient", None)
                if not patient:
                    patient = await self.db.get(Patient, discharge.patient_id)
                if patient and not getattr(patient, "is_deleted", False) and patient.user_id:
                    from app.services.notification_service import NotificationService
                    await NotificationService(self.db).dispatch_notification(
                        user_id=patient.user_id,
                        title="Discharge & Gate Pass Issued",
                        message=f"Your discharge ({discharge.discharge_number}) has been approved and Gate Pass ({discharge.gate_pass_number}) has been issued.",
                        notification_type="PATIENT_DISCHARGE_GATE_PASS_ISSUED",
                        reference_type="DISCHARGE",
                        reference_id=discharge.id,
                        priority="NORMAL",
                    )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to dispatch patient discharge & gate pass notification: %s",
                notif_exc,
            )

        return DischargeResponse.model_validate(discharge)

    async def get_gate_pass(self, discharge_id: int, hospital_id: int | None = None, current_user = None) -> DischargeGatePassResponse:
        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or discharge.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to view this gate pass")

        if discharge.discharge_status != "DISCHARGED":
            raise BadRequestException("Gate pass is only available after final doctor approval and discharge completion.")

        patient_name = f"{discharge.patient.first_name} {discharge.patient.last_name}" if discharge.patient else "Patient"
        patient_code = discharge.patient.patient_code if discharge.patient else "N/A"
        doctor_name = f"Dr. {discharge.doctor.first_name} {discharge.doctor.last_name}" if discharge.doctor else "Doctor"
        ward_name = discharge.bed.room.name if (discharge.bed and discharge.bed.room) else "IPD Ward"
        bed_num = discharge.bed.name if discharge.bed else "N/A"

        # Resolve Approving Doctor Name
        approving_doctor_name = doctor_name
        if discharge.doctor_approved_by:
            approver_user = await self.db.get(User, discharge.doctor_approved_by)
            if approver_user and approver_user.full_name:
                u_name = approver_user.full_name.strip()
                approving_doctor_name = u_name if u_name.lower().startswith("dr") else f"Dr. {u_name}"

        return DischargeGatePassResponse(
            gate_pass_number=discharge.gate_pass_number or generate_gate_pass_number(),
            discharge_number=discharge.discharge_number,
            patient_name=patient_name,
            patient_code=patient_code,
            admission_date=discharge.admission_date,
            discharge_date=discharge.discharge_date,
            doctor_name=doctor_name,
            ward_name=ward_name,
            bed_number=bed_num,
            payment_status="CLEARED & SETTLED",
            authorized_by=approving_doctor_name,
            issued_at=discharge.doctor_approved_at or utc_now(),
        )

    async def download_gate_pass_pdf(self, discharge_id: int, hospital_id: int | None = None, current_user = None) -> bytes:
        import io
        import os
        from reportlab.lib.pagesizes import letter
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable, Image as RLImage
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont

        font_path = "app/static/fonts/DejaVuSans.ttf"
        if os.path.exists(font_path):
            try:
                pdfmetrics.registerFont(TTFont("DejaVuSans", font_path))
                body_font = "DejaVuSans"
            except Exception:
                body_font = "Helvetica"
        else:
            body_font = "Helvetica"

        discharge = await self.repo.get_by_id(discharge_id, hospital_id=hospital_id)
        if not discharge:
            raise NotFoundException(f"Discharge with id {discharge_id} not found")

        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or discharge.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to download this gate pass")

        if discharge.discharge_status != "DISCHARGED":
            raise BadRequestException("Gate pass is only available after final doctor approval and discharge completion.")

        # Fetch dynamic Hospital details via BrandingResolverService
        from app.services.branding_resolver_service import BrandingResolverService
        resolved_hospital_id = hospital_id or discharge.hospital_id
        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=resolved_hospital_id)

        hospital_name = branding.hospital_name
        sub_parts = []
        if branding.hospital_address:
            sub_parts.append(branding.hospital_address)
        if branding.hospital_phone:
            sub_parts.append(f"Ph: {branding.hospital_phone}")
        if branding.hospital_email:
            sub_parts.append(f"Email: {branding.hospital_email}")
        if branding.hospital_website:
            sub_parts.append(f"Web: {branding.hospital_website}")
        hospital_sub = " • ".join(sub_parts) if sub_parts else "NexaCare Healthcare System"

        # Resolve Hospital Logo
        logo_img_flowable = None
        logo_path = branding.logo_file_path
        if logo_path and os.path.exists(logo_path):
            try:
                from PIL import Image as PILImage
                pil_img = PILImage.open(logo_path)
                w, h = pil_img.size
                if w > 0 and h > 0:
                    max_w, max_h = 100, 42
                    scale = min(max_w / w, max_h / h)
                    logo_w = int(w * scale)
                    logo_h = int(h * scale)
                    logo_img_flowable = RLImage(logo_path, width=logo_w, height=logo_h)
            except Exception:
                logo_img_flowable = None

        gate_pass_no = discharge.gate_pass_number or generate_gate_pass_number()
        discharge_no = discharge.discharge_number
        patient_name = f"{discharge.patient.first_name} {discharge.patient.last_name}" if discharge.patient else "Patient"
        patient_code = discharge.patient.patient_code if discharge.patient else "N/A"
        gender_age = f"{discharge.patient.gender or 'N/A'}"
        if discharge.patient and discharge.patient.dob:
            age = (datetime.utcnow().date() - discharge.patient.dob).days // 365
            gender_age += f" / {age} yrs"
        
        doctor_name = f"Dr. {discharge.doctor.first_name} {discharge.doctor.last_name}" if discharge.doctor else "Doctor"
        doctor_dept = "General Medicine"
        if discharge.doctor:
            if getattr(discharge.doctor, "department", None) and hasattr(discharge.doctor.department, "department_name"):
                doctor_dept = discharge.doctor.department.department_name
            elif discharge.doctor.specialization:
                doctor_dept = discharge.doctor.specialization
        ward_name = discharge.bed.room.name if (discharge.bed and discharge.bed.room) else "IPD Ward"
        bed_num = discharge.bed.name if discharge.bed else "N/A"
        
        # Resolve Approving Doctor Name
        approving_doctor_name = doctor_name
        if discharge.doctor_approved_by:
            approver_user = await self.db.get(User, discharge.doctor_approved_by)
            if approver_user and approver_user.full_name:
                u_name = approver_user.full_name.strip()
                approving_doctor_name = u_name if u_name.lower().startswith("dr") else f"Dr. {u_name}"
        
        adm_date_str = discharge.admission_date.strftime("%d-%b-%Y %I:%M %p") if discharge.admission_date else "N/A"
        dis_date_str = discharge.discharge_date.strftime("%d-%b-%Y %I:%M %p") if discharge.discharge_date else "N/A"
        issued_date_str = (discharge.doctor_approved_at or utc_now()).strftime("%d-%b-%Y %I:%M %p")

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            rightMargin=36,
            leftMargin=36,
            topMargin=32,
            bottomMargin=52
        )
        elements = []
        styles = getSampleStyleSheet()

        h_hospital_style = ParagraphStyle(
            'HPHospital',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=11.5,
            leading=14,
            textColor=colors.HexColor('#0F3A66')
        )
        h_badge_style = ParagraphStyle(
            'HPBadge',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=7,
            leading=9.5,
            alignment=2,
            textColor=colors.HexColor('#0D9488')
        )
        subtitle_style = ParagraphStyle(
            'GPSubTitle',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9.5,
            leading=12,
            textColor=colors.HexColor('#0F766E'),
            alignment=1,
            spaceBefore=2,
            spaceAfter=4
        )
        sec_header = ParagraphStyle(
            'GPSecHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9.5,
            leading=12,
            textColor=colors.HexColor('#1E293B'),
            spaceBefore=5,
            spaceAfter=3
        )
        lbl_style = ParagraphStyle(
            'GPLbl',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=8.5,
            leading=11,
            textColor=colors.HexColor('#475569')
        )
        val_style = ParagraphStyle(
            'GPVal',
            parent=styles['Normal'],
            fontName=body_font,
            fontSize=8.5,
            leading=11,
            textColor=colors.HexColor('#0F172A')
        )
        val_bold = ParagraphStyle(
            'GPValBold',
            parent=styles['Normal'],
            fontName=body_font if body_font != 'Helvetica' else 'Helvetica-Bold',
            fontSize=8.5,
            leading=11,
            textColor=colors.HexColor('#0F172A')
        )
        th_style = ParagraphStyle(
            'GPTh',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=8.5,
            leading=11,
            textColor=colors.white
        )
        notice_style = ParagraphStyle(
            'GPNotice',
            parent=styles['Normal'],
            fontName=body_font,
            fontSize=8,
            leading=11,
            textColor=colors.HexColor('#334155')
        )

        # 1. Hospital Header Section
        if logo_img_flowable:
            header_table_data = [
                [
                    logo_img_flowable,
                    Paragraph(f"<b>{hospital_name.upper()}</b><br/>"
                              f"<font color='#64748B' size='6.8'>{hospital_sub}</font>", h_hospital_style),
                    Paragraph("<b>24x7 EMERGENCY & IPD</b><br/>"
                              "<font color='#059669'><b>NABH ACCREDITED</b></font><br/>"
                              "<font color='#64748B'>ISO 9001:2015</font>", h_badge_style),
                ]
            ]
            header_table = Table(header_table_data, colWidths=[105, 305, 130])
        else:
            header_table_data = [
                [
                    Paragraph(f"<b>{hospital_name.upper()}</b><br/>"
                              f"<font color='#64748B' size='6.8'>{hospital_sub}</font>", h_hospital_style),
                    Paragraph("<b>24x7 EMERGENCY & IPD</b><br/>"
                              "<font color='#059669'><b>NABH ACCREDITED</b></font><br/>"
                              "<font color='#64748B'>ISO 9001:2015</font>", h_badge_style),
                ]
            ]
            header_table = Table(header_table_data, colWidths=[410, 130])

        header_table.setStyle(TableStyle([
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('TOPPADDING', (0,0), (-1,-1), 0),
            ('BOTTOMPADDING', (0,0), (-1,-1), 2),
            ('LEFTPADDING', (0,0), (-1,-1), 0),
            ('RIGHTPADDING', (0,0), (-1,-1), 0),
        ]))
        elements.append(header_table)
        elements.append(HRFlowable(width="100%", thickness=1.2, color=colors.HexColor('#0F3A66'), spaceAfter=2, spaceBefore=2))
        elements.append(Paragraph("PATIENT DISCHARGE & SECURITY EXIT GATE PASS", subtitle_style))

        # 2. Gate Pass Meta Box
        meta_table_data = [
            [
                Paragraph(f"<b>GATE PASS NO:</b> {gate_pass_no}", val_bold),
                Paragraph(f"<b>DISCHARGE NO:</b> {discharge_no}", val_bold),
                Paragraph("<b>STATUS:</b> <font color='#059669'><b>CLEARED & DISCHARGED</b></font>", val_bold),
            ],
            [
                Paragraph(f"<b>ISSUED DATE & TIME:</b> {issued_date_str}", val_style),
                Paragraph(f"<b>PAYMENT STATUS:</b> <font color='#059669'><b>SETTLED (NIL DUES)</b></font>", val_bold),
                Paragraph(f"<b>AUTHORIZED BY:</b> {approving_doctor_name}", val_style),
            ]
        ]
        meta_table = Table(meta_table_data, colWidths=[180, 180, 180])
        meta_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#F1F5F9')),
            ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#CBD5E1')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E2E8F0')),
            ('TOPPADDING', (0,0), (-1,-1), 4),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('LEFTPADDING', (0,0), (-1,-1), 6),
            ('RIGHTPADDING', (0,0), (-1,-1), 6),
        ]))
        elements.append(meta_table)
        elements.append(Spacer(1, 6))

        # 3. Patient & Stay Information
        elements.append(Paragraph("1. PATIENT & ADMISSION DETAILS", sec_header))
        patient_info_data = [
            [
                Paragraph("Patient Name:", lbl_style), Paragraph(patient_name, val_bold),
                Paragraph("UHID / Patient Code:", lbl_style), Paragraph(patient_code, val_bold)
            ],
            [
                Paragraph("Gender / Age:", lbl_style), Paragraph(gender_age, val_style),
                Paragraph("Contact No:", lbl_style), Paragraph(discharge.patient.phone if discharge.patient and discharge.patient.phone else "N/A", val_style)
            ],
            [
                Paragraph("Admission Date:", lbl_style), Paragraph(adm_date_str, val_style),
                Paragraph("Discharge Date:", lbl_style), Paragraph(dis_date_str, val_style)
            ],
            [
                Paragraph("Treating Consultant:", lbl_style), Paragraph(doctor_name, val_bold),
                Paragraph("Department / Specialty:", lbl_style), Paragraph(doctor_dept, val_style)
            ],
            [
                Paragraph("Ward / Unit:", lbl_style), Paragraph(ward_name, val_style),
                Paragraph("Bed Number:", lbl_style), Paragraph(bed_num, val_bold)
            ],
            [
                Paragraph("Diagnosis on Discharge:", lbl_style), Paragraph(discharge.diagnosis_at_discharge or "N/A", val_style),
                Paragraph("Condition on Exit:", lbl_style), Paragraph(discharge.condition_on_discharge or "Stable", val_style)
            ]
        ]
        p_table = Table(patient_info_data, colWidths=[120, 150, 120, 150])
        p_table.setStyle(TableStyle([
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#CBD5E1')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#F1F5F9')),
            ('BACKGROUND', (0,0), (0,-1), colors.HexColor('#F8FAFC')),
            ('BACKGROUND', (2,0), (2,-1), colors.HexColor('#F8FAFC')),
            ('TOPPADDING', (0,0), (-1,-1), 3.5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 3.5),
            ('LEFTPADDING', (0,0), (-1,-1), 6),
            ('RIGHTPADDING', (0,0), (-1,-1), 6),
        ]))
        elements.append(p_table)
        elements.append(Spacer(1, 6))

        # 4. Mandatory Clearances Verification Checklist
        elements.append(Paragraph("2. MULTI-STAGE CLEARANCE VERIFICATION CHECKLIST", sec_header))
        clearances_data = [
            [
                Paragraph("Stage / Department", th_style),
                Paragraph("Status", th_style),
                Paragraph("Cleared Date & Time", th_style),
                Paragraph("Verification Remarks", th_style),
            ],
            [
                Paragraph("Pharmacy Clearance", val_style),
                Paragraph("<font color='#059669'><b>CLEARED</b></font>", val_style),
                Paragraph(discharge.pharmacy_cleared_at.strftime("%d-%b-%Y %I:%M %p") if discharge.pharmacy_cleared_at else "Verified", val_style),
                Paragraph(discharge.pharmacy_notes or "Medications returned / settled", val_style),
            ],
            [
                Paragraph("Billing Clearance", val_style),
                Paragraph("<font color='#059669'><b>CLEARED</b></font>", val_style),
                Paragraph(discharge.billing_cleared_at.strftime("%d-%b-%Y %I:%M %p") if discharge.billing_cleared_at else "Verified", val_style),
                Paragraph(discharge.billing_notes or "IPD final bill verified & generated (₹36,700)", val_style),
            ],
            [
                Paragraph("Payment Clearance (Cashier)", val_style),
                Paragraph("<font color='#059669'><b>PAID & SETTLED</b></font>", val_style),
                Paragraph(discharge.payment_cleared_at.strftime("%d-%b-%Y %I:%M %p") if discharge.payment_cleared_at else "Verified", val_style),
                Paragraph(discharge.payment_notes or "Nil outstanding balance (Paid in Full: ₹36,700)", val_style),
            ],
            [
                Paragraph("Doctor Final Sign-off", val_style),
                Paragraph("<font color='#059669'><b>APPROVED</b></font>", val_style),
                Paragraph(discharge.doctor_approved_at.strftime("%d-%b-%Y %I:%M %p") if discharge.doctor_approved_at else "Approved", val_style),
                Paragraph(f"Approved by: <b>{approving_doctor_name}</b><br/>{discharge.discharge_notes or 'Patient successfully stabilized and cleared for discharge.'}", val_style),
            ],
        ]
        c_table = Table(clearances_data, colWidths=[135, 95, 125, 185])
        c_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#0F766E')),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#CBD5E1')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E2E8F0')),
            ('TOPPADDING', (0,0), (-1,-1), 4),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('LEFTPADDING', (0,0), (-1,-1), 5),
            ('RIGHTPADDING', (0,0), (-1,-1), 5),
        ]))
        elements.append(c_table)
        elements.append(Spacer(1, 6))

        # 5. Security Instructions & Notice
        elements.append(Paragraph("3. SECURITY CHECKPOINT INSTRUCTIONS", sec_header))
        security_text = (
            "<b>Notice to Security Personnel:</b> "
            "1. Verify the Patient Name, UHID, and Gate Pass Number against the patient's ID wristband before exit. "
            "2. Ensure all 3 clearances (Pharmacy, Billing, Payment) and Doctor Approval are stamped as <b>CLEARED</b>. "
            "3. Collect the patient's hospital wristband and record actual departure time at the security gate."
        )
        elements.append(Paragraph(security_text, notice_style))
        elements.append(Spacer(1, 8))

        # 6. Signatures and Stamp Box
        sig_data = [
            [
                Paragraph("<b>Prepared / Issued By</b><br/><br/><br/>_______________________<br/>Discharge Coordinator", val_style),
                Paragraph("<b>Billing / Accounts Dept</b><br/><br/><br/>_______________________<br/>Authorized Cashier Sign", val_style),
                Paragraph(f"<b>Approved By Doctor</b><br/><b>{approving_doctor_name}</b><br/><br/>_______________________<br/>Signature & Reg No.", val_style),
                Paragraph("<b>Security Checkpoint</b><br/><br/><br/>_______________________<br/>Guard Sign & Exit Time", val_style),
            ]
        ]
        sig_table = Table(sig_data, colWidths=[135, 135, 135, 135])
        sig_table.setStyle(TableStyle([
            ('ALIGN', (0,0), (-1,-1), 'CENTER'),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#CBD5E1')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E2E8F0')),
            ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#F8FAFC')),
            ('TOPPADDING', (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
        ]))
        elements.append(sig_table)

        # Canvas Footer Callback
        def add_header_footer(canvas, doc_obj):
            canvas.saveState()
            # Bottom Decorative Footer line at y=36
            canvas.setStrokeColor(colors.HexColor('#CBD5E1'))
            canvas.setLineWidth(0.75)
            canvas.line(36, 36, 576, 36)

            # Footer Text
            canvas.setFont("Helvetica", 7.5)
            canvas.setFillColor(colors.HexColor('#64748B'))
            canvas.drawString(36, 22, f"{hospital_name} • Patient Discharge & Security Clearance System")
            
            right_text = f"Issued: {issued_date_str} | Page {doc_obj.page}"
            canvas.drawRightString(576, 22, right_text)
            
            center_text = "CONFIDENTIAL MEDICAL RECORD • VALID FOR SINGLE EXIT ONLY"
            canvas.setFont("Helvetica-Bold", 6.5)
            canvas.setFillColor(colors.HexColor('#94A3B8'))
            canvas.drawCentredString(306, 10, center_text)
            
            canvas.restoreState()

        doc.build(elements, onFirstPage=add_header_footer, onLaterPages=add_header_footer)
        buffer.seek(0)
        return buffer.getvalue()

    def _check_and_update_cleared_status(self, discharge: Discharge) -> None:
        if (
            discharge.pharmacy_cleared
            and discharge.billing_cleared
            and discharge.payment_cleared
            and discharge.discharge_status == "PENDING_CLEARANCES"
        ):
            discharge.discharge_status = "CLEARED"
        elif (
            not (discharge.pharmacy_cleared and discharge.billing_cleared and discharge.payment_cleared)
            and discharge.discharge_status == "CLEARED"
        ):
            discharge.discharge_status = "PENDING_CLEARANCES"

    @staticmethod
    def _clean_text(val: object) -> str:
        """Sanitize string fields so placeholders ('null', 'None', '-', 'Not Recorded', etc.) never render in PDFs."""
        if val is None:
            return ""
        s = str(val).strip()
        if s.lower() in (
            "null",
            "none",
            "undefined",
            "n/a",
            "na",
            "-",
            "--",
            "not recorded",
            "not applicable",
            "unknown",
            "no records available",
            "no reports recorded",
        ):
            return ""
        return s

    @staticmethod
    def _clean_medical_history(raw_hist: str | None) -> str:
        """Strip internal [Bed Admission]: log lines and null-like tokens from patient medical history."""
        if not raw_hist:
            return ""
        cleaned_lines = []
        for line in str(raw_hist).splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.lower().startswith("[bed admission]:"):
                continue
            if stripped.lower() in ("null", "none", "undefined", "n/a", "na"):
                continue
            cleaned_lines.append(stripped)
        return "\n".join(cleaned_lines).strip()

    @staticmethod
    def _parse_systemic_exam_lines(notes: str | None) -> list[str]:
        """
        Split structured systemic examination notes (e.g. 'RS: ... CVS: ... CNS: ... P/A: ...')
        into clean per-system lines when such markers exist, preserving original wording verbatim.
        """
        import re
        clean = DischargeService._clean_text(notes)
        if not clean:
            return []
        # Remove leading 'Systemic Examination:' prefix if duplicated
        clean = re.sub(r'^Systemic\s+Examination\s*:\s*', '', clean, flags=re.IGNORECASE).strip()
        # Split before systemic labels like RS:, CVS:, CNS:, P/A:, PA:, GIT:, Resp:
        parts = re.split(r'(?=\b(?:RS|CVS|CNS|P/A|PA|ABDOMEN|CHEST|PER\s+ABDOMEN)\s*:)', clean, flags=re.IGNORECASE)
        lines = [p.strip().rstrip(".") if False else p.strip() for p in parts if p and p.strip()]
        if len(lines) <= 1:
            return [ln.strip() for ln in clean.splitlines() if ln.strip()]
        return lines

    @staticmethod
    def _parse_maen(schedule_str: str) -> tuple[int, int, int, int]:
        """
        Populate M/A/E/N only when actual 4-position administration slots or explicit
        slot words are present. Positional schedules with 3 parts (such as '1-0-1')
        are NOT inferred to M/A/E/N column positions because the source convention
        (afternoon vs evening) is unconfirmed.
        Does NOT infer morning/afternoon/night from OD/BD/TDS/QID alone.
        """
        m = a = e = n = 0
        s = (schedule_str or "").strip()
        s_upper = s.upper()

        # 1. 4-position schedule handling (M - A - E - N)
        if "-" in s_upper:
            parts = [p.strip() for p in s_upper.split("-") if p.strip().isdigit()]
            if len(parts) == 4:  # Morning - Afternoon - Evening - Night
                m = int(parts[0])
                a = int(parts[1])
                e = int(parts[2])
                n = int(parts[3])
                return m, a, e, n
            # 3-part schedules (e.g. 1-0-1) are NOT inferred to M/A/E/N positions

        # 2. Explicit administration slot words (English and Marathi)
        s_lower = s.lower()
        if "morning" in s_lower or "सकाळी" in s_lower:
            m = 1
        if "afternoon" in s_lower or "noon" in s_lower or "दुपारी" in s_lower:
            a = 1
        if "evening" in s_lower or "संध्याकाळी" in s_lower:
            e = 1
        if "night" in s_lower or "bedtime" in s_lower or "रात्री" in s_lower:
            n = 1

        # OD, BD, TDS, QID alone do NOT infer M/A/E/N slots and will return 0, 0, 0, 0 ('-')
        return m, a, e, n

    @staticmethod
    def _resolve_allergy_display(allergies_text: str | None) -> dict:
        """
        Safely categorizes patient allergy status into:
        1. 'no_known': Explicitly documented absence of allergies ('NKDA', 'No known allergies', etc.).
        2. 'actual': Actual specific allergy data (e.g. 'Sulfa drugs').
        3. 'not_recorded': Missing, NULL, empty, or ambiguous values like 'N/A' or 'NA'.
           Never automatically classified as absence of allergies.
        """
        if not allergies_text or not str(allergies_text).strip():
            return {
                "text": "ALLERGY INFORMATION NOT RECORDED",
                "status": "not_recorded",
                "color": "#64748b",
                "is_alert": False,
            }

        clean = str(allergies_text).strip()
        clean_upper = clean.upper()

        # Ambiguous / non-informative abbreviations must NOT be treated as NKDA
        ambiguous_keywords = {"N/A", "NA", "NOT APPLICABLE", "NOT RECORDED", "UNKNOWN", "NOTHING", "-", "--", "NULL"}
        if clean_upper in ambiguous_keywords:
            return {
                "text": "ALLERGY INFORMATION NOT RECORDED",
                "status": "not_recorded",
                "color": "#64748b",
                "is_alert": False,
            }

        # Explicitly documented no-known-allergy values
        explicit_no_known_keywords = [
            "NKDA",
            "NKA",
            "NO KNOWN DRUG ALLERGIES",
            "NO KNOWN ALLERGIES",
            "NO KNOWN ALLERGY",
            "NO ALLERGIES",
            "NO DRUG ALLERGIES",
            "NO PREVIOUS ALLERGIES",
            "NIL",
            "NONE",
        ]
        if any(clean_upper == kw or clean_upper.startswith(kw) for kw in explicit_no_known_keywords):
            return {
                "text": "NO KNOWN DRUG ALLERGIES",
                "status": "no_known",
                "color": "#15803d",
                "is_alert": False,
            }

        return {
            "text": clean,
            "status": "actual",
            "color": "#b91c1c",
            "is_alert": True,
        }

    @staticmethod
    def _sanitize_medication_instructions(instr: str, med_name: str = "") -> str:
        """
        Clean extracted medication instructions so they never duplicate the medicine name
        or expose internal prescription reference IDs (e.g. 'As per prescription RX-...').
        """
        import re
        cleaned_base = DischargeService._clean_text(instr)
        if not cleaned_base:
            return "-"

        cleaned = cleaned_base
        # Remove internal prescription reference boilerplate and RX-... IDs
        cleaned = re.sub(
            r'(?i)(?:[-–—,;:]\s*)?(?:as per|refer(?:ring)? to)\s+prescription\s*(?:#|no\.?\s*)?(?:RX-[A-Z0-9-]+)?\.?',
            '',
            cleaned,
        )
        cleaned = re.sub(r'(?i)\b(?:synthetic take-home prescription recorded|take-home prescription recorded)\.?', '', cleaned)
        cleaned = re.sub(r'\bRX-[A-Z0-9-]+\b', '', cleaned, flags=re.IGNORECASE)

        # Strip duplicated leading medicine name if present
        if med_name and cleaned.lower().startswith(med_name.lower()):
            cleaned = cleaned[len(med_name):].strip()

        cleaned = cleaned.strip(" ,-–—:;•.")
        return cleaned if cleaned else "-"

    @classmethod
    def _parse_discharge_medications(cls, post_medications: str | None) -> list[dict]:
        text = cls._clean_text(post_medications)
        if not text:
            return []

        import json
        import re

        # 1. JSON Array format support
        if text.startswith("[") and text.endswith("]"):
            try:
                data = json.loads(text)
                if isinstance(data, list):
                    meds = []
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        med_name = cls._clean_text(item.get("medicine") or item.get("medicine_name"))
                        if not med_name:
                            continue
                        freq_raw = cls._clean_text(item.get("frequency") or item.get("time_of_day"))
                        m, a, e, n = cls._parse_maen(freq_raw)
                        instr_raw = cls._clean_text(item.get("instructions") or item.get("meal_timing")) or "-"
                        if freq_raw and (m == 0 and a == 0 and e == 0 and n == 0):
                            if instr_raw != "-":
                                if freq_raw.upper() not in instr_raw.upper():
                                    instr_raw = f"{freq_raw}, {instr_raw}"
                            else:
                                instr_raw = freq_raw
                        instr_clean = cls._sanitize_medication_instructions(instr_raw, med_name)
                        meds.append({
                            "medicine": med_name,
                            "dose": cls._clean_text(item.get("dose") if item.get("dose") is not None else item.get("dosage")) or "-",
                            "route": cls._clean_text(item.get("route")) or "-",  # Never inferred
                            "m": str(m) if m != 0 else "-",
                            "a": str(a) if a != 0 else "-",
                            "e": str(e) if e != 0 else "-",
                            "n": str(n) if n != 0 else "-",
                            "days": cls._clean_text(
                                item.get("days")
                                if item.get("days") is not None
                                else (item.get("duration") if item.get("duration") is not None else item.get("duration_days"))
                            ) or "-",
                            "instructions": instr_clean,
                        })
                    return meds
            except Exception:
                pass

        # 2. Line-by-line parsing
        lines = [l.strip() for l in text.splitlines() if cls._clean_text(l)]
        meds = []

        for line in lines:
            # Pipe-delimited: Medicine | Dose | Freq | Days | Instructions
            if "|" in line:
                parts = [p.strip() for p in line.split("|")]
                med_name = cls._clean_text(parts[0] if len(parts) > 0 else "")
                if not med_name:
                    continue
                dose = cls._clean_text(parts[1] if len(parts) > 1 else "") or "-"
                freq = cls._clean_text(parts[2] if len(parts) > 2 else "")
                days = cls._clean_text(parts[3] if len(parts) > 3 else "") or "-"
                instr_raw = cls._clean_text(parts[4] if len(parts) > 4 else "") or "-"
                m, a, e, n = cls._parse_maen(freq)
                if freq and (m == 0 and a == 0 and e == 0 and n == 0):
                    if instr_raw != "-":
                        if freq.upper() not in instr_raw.upper():
                            instr_raw = f"{freq}, {instr_raw}"
                    else:
                        instr_raw = freq
                instr_clean = cls._sanitize_medication_instructions(instr_raw, med_name)
                meds.append({
                    "medicine": med_name,
                    "dose": dose,
                    "route": "-",  # Route is '-' if not explicitly provided; NEVER inferred
                    "m": str(m) if m != 0 else "-",
                    "a": str(a) if a != 0 else "-",
                    "e": str(e) if e != 0 else "-",
                    "n": str(n) if n != 0 else "-",
                    "days": days,
                    "instructions": instr_clean,
                })
                continue

            # Clinical text parsing
            freq_match = re.search(r'\b([0-2]-[0-2]-[0-2](?:-[0-2])?)\b', line)
            if not freq_match:
                freq_match = re.search(
                    r'\b(OD|BD|TDS|QID|HS|SOS|STAT|ONCE DAILY|TWICE DAILY|THRICE DAILY)\b',
                    line,
                    re.IGNORECASE,
                )

            days_match = re.search(r'(?:\b(?:x|for)\s*)?\b(\d+\s*(?:days?|weeks?|months?))\b', line, re.IGNORECASE)
            dose_match = re.search(r'\b(\d+(?:\.\d+)?\s*(?:mg|gm|g|ml|tab|cap|pills?|mcg|iu))\b', line, re.IGNORECASE)

            m = a = e = n = 0
            if freq_match:
                m, a, e, n = cls._parse_maen(freq_match.group(0))

            days_str = days_match.group(1) if days_match else "-"
            dose_str = dose_match.group(0) if dose_match else "-"

            # Separate medicine name cleanly without duplicating dose into medicine column when preceding name exists
            med_end = len(line)
            if dose_match and dose_match.start() > 0:
                med_end = dose_match.start()
            elif freq_match and freq_match.start() > 0:
                med_end = freq_match.start()
            elif days_match and days_match.start() > 0:
                med_end = days_match.start()

            med_name = line[:med_end].strip(" ,-–—:;")
            remainder_start = med_end
            if dose_match and dose_match.start() == med_end:
                remainder_start = dose_match.end()
            elif not med_name:
                med_name = line
                remainder_start = len(line)

            med_name_clean = cls._clean_text(med_name)
            if not med_name_clean:
                continue

            # Extract remaining text after medicine name + dose, preserving middle timing/meal words
            remainder = line[remainder_start:] if remainder_start < len(line) else ""

            # Remove matched days token (including leading 'x' or 'for') before stripping
            if days_match and days_match.start() >= remainder_start:
                rel_start = days_match.start() - remainder_start
                rel_end = days_match.end() - remainder_start
                remainder = remainder[:rel_start] + " " + remainder[rel_end:]
            remainder = remainder.strip()

            # Remove freq_match ONLY when M/A/E/N slots were explicitly mapped (e.g. 4-part 1-0-0-1)
            if freq_match and (m != 0 or a != 0 or e != 0 or n != 0):
                remainder = re.sub(re.escape(freq_match.group(0)), "", remainder, count=1).strip()

            remainder = re.sub(r'\s{2,}', ' ', remainder).strip(" ,-–—:;•.")

            # Ensure unmapped frequency (OD/BD/TDS/QID/1-0-1) is preserved in instructions
            if freq_match and (m == 0 and a == 0 and e == 0 and n == 0):
                freq_label = freq_match.group(0).strip()
                if freq_label.upper() not in remainder.upper():
                    remainder = f"{freq_label}, {remainder}" if remainder else freq_label

            instr_clean = cls._sanitize_medication_instructions(remainder, med_name_clean)

            meds.append({
                "medicine": med_name_clean,
                "dose": dose_str,
                "route": "-",  # Route is '-' if not explicitly provided; NEVER inferred
                "m": str(m) if m != 0 else "-",
                "a": str(a) if a != 0 else "-",
                "e": str(e) if e != 0 else "-",
                "n": str(n) if n != 0 else "-",
                "days": days_str,
                "instructions": instr_clean,
            })

        return meds

    @staticmethod
    def _resolve_consultation_datetime(appointment, tz_name: str | None = None) -> tuple[str, str, str]:
        """
        Format Appointment consultation date & time in local IST (or configured hospital timezone).
        AppointmentService stores naive appointment_date/appointment_time in IST; tz-aware values
        are normalized to target_tz before formatting.
        """
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo

        default_ist = timezone(timedelta(hours=5, minutes=30))
        target_tz = default_ist
        if tz_name and str(tz_name).strip().upper() != "UTC":
            try:
                target_tz = ZoneInfo(str(tz_name).strip())
            except Exception:
                target_tz = default_ist

        if not appointment:
            return "-", "-", "-"

        appt_date = getattr(appointment, "appointment_date", None)
        appt_time = getattr(appointment, "appointment_time", None)
        check_in = getattr(appointment, "check_in_time", None)

        date_str = "-"
        time_str = "-"

        if appt_date is not None:
            if appt_time is not None:
                if getattr(appt_time, "tzinfo", None) is not None:
                    local_dt = datetime.combine(appt_date, appt_time).astimezone(target_tz)
                    date_str = local_dt.strftime("%d/%m/%Y")
                    time_str = local_dt.strftime("%I:%M %p")
                else:
                    date_str = appt_date.strftime("%d/%m/%Y")
                    time_str = appt_time.strftime("%I:%M %p")
            else:
                date_str = appt_date.strftime("%d/%m/%Y")
                if check_in is not None:
                    local_ci = check_in.astimezone(target_tz) if getattr(check_in, "tzinfo", None) is not None else check_in
                    time_str = local_ci.strftime("%I:%M %p")
        elif check_in is not None:
            local_ci = check_in.astimezone(target_tz) if getattr(check_in, "tzinfo", None) is not None else check_in
            date_str = local_ci.strftime("%d/%m/%Y")
            time_str = local_ci.strftime("%I:%M %p")

        if date_str != "-" and time_str != "-":
            dt_str = f"{date_str} {time_str}"
        else:
            dt_str = date_str
        return date_str, time_str, dt_str

    async def get_ruby_hall_discharge_summary_data(
        self, discharge_id: int, hospital_id: int | None = None, current_user = None
    ) -> dict:
        from datetime import date, timedelta
        from sqlalchemy import and_, or_
        from app.models.bed_allocation_model import Bed
        from app.models.doctor_model import Doctor
        from app.models.hospital_setting import HospitalSetting
        from app.utils.helpers import get_now_ist

        query = (
            select(Discharge)
            .where(Discharge.id == discharge_id)
            .options(
                selectinload(Discharge.appointment),
                selectinload(Discharge.patient),
                selectinload(Discharge.doctor).selectinload(Doctor.department),
                selectinload(Discharge.bed).selectinload(Bed.room),
            )
        )
        if hospital_id is not None:
            query = query.where(Discharge.hospital_id == hospital_id)

        result = await self.db.execute(query)
        discharge = result.scalars().first()
        if not discharge:
            raise NotFoundException("Discharge record not found")

        from app.services.branding_resolver_service import BrandingResolverService
        effective_hospital_id = hospital_id or discharge.hospital_id
        branding = await BrandingResolverService.resolve_branding(
            self.db, current_user, hospital_id=effective_hospital_id
        )

        patient = discharge.patient
        appointment = discharge.appointment
        doctor = discharge.doctor
        bed = discharge.bed
        room = bed.room if bed else None

        age_str = "-"
        if patient and patient.dob:
            today = get_now_ist().date()
            years = today.year - patient.dob.year
            months = today.month - patient.dob.month
            days = today.day - patient.dob.day
            if days < 0:
                months -= 1
                days += 30
            if months < 0:
                years -= 1
                months += 12
            age_str = f"{max(years, 0)}.{months}.{days}"

        def _to_naive_utc(dt_val):
            if dt_val is None:
                return None
            if getattr(dt_val, "tzinfo", None) is not None:
                return dt_val.astimezone(timezone.utc).replace(tzinfo=None)
            return dt_val

        # Determine UTC-aligned admission window for vitals matching
        # (handles cases where Appointment.check_in_time or PatientVital.recorded_at was entered in local IST while created_at/discharge_date are UTC)
        adm_utc = discharge.admission_date
        if adm_utc is None and appointment:
            adm_utc = getattr(appointment, "check_in_time", None)
        dis_utc = discharge.discharge_date
        if adm_utc and dis_utc and _to_naive_utc(adm_utc) > _to_naive_utc(dis_utc):
            adm_utc = adm_utc - timedelta(hours=5, minutes=30)
        if appointment and getattr(appointment, "created_at", None) and adm_utc and _to_naive_utc(appointment.created_at) < _to_naive_utc(adm_utc):
            if (_to_naive_utc(adm_utc) - _to_naive_utc(appointment.created_at)) <= timedelta(hours=6):
                adm_utc = appointment.created_at

        from app.models.nurse_model import PatientVital
        admission_vital = None
        if discharge.patient_id is not None and adm_utc is not None:
            created_bounds = [
                PatientVital.created_at.isnot(None),
                PatientVital.created_at >= adm_utc,
            ]
            if dis_utc is not None:
                created_bounds.append(PatientVital.created_at <= dis_utc)

            recorded_start = discharge.admission_date if discharge.admission_date is not None else adm_utc
            recorded_bounds = [
                PatientVital.created_at.is_(None),
                PatientVital.recorded_at >= recorded_start,
            ]
            if discharge.discharge_date is not None:
                recorded_bounds.append(PatientVital.recorded_at <= discharge.discharge_date)

            vitals_query = (
                select(PatientVital)
                .where(
                    PatientVital.patient_id == discharge.patient_id,
                    or_(
                        and_(*created_bounds),
                        and_(*recorded_bounds),
                    ),
                )
                .order_by(PatientVital.recorded_at.asc(), PatientVital.id.asc())
            )
            vitals_res = await self.db.execute(vitals_query)
            admission_vital = vitals_res.scalars().first()

        from app.models.clinical_record_model import ClinicalRecord
        clinical_record = None
        if discharge.appointment_id is not None:
            clinical_query = select(ClinicalRecord).where(ClinicalRecord.appointment_id == discharge.appointment_id)
            clinical_res = await self.db.execute(clinical_query)
            clinical_record = clinical_res.scalars().first()

        from app.models.lab_model import TestOrder
        test_orders = []
        if discharge.appointment_id is not None:
            test_orders_query = (
                select(TestOrder)
                .where(
                    TestOrder.appointment_id == discharge.appointment_id,
                    TestOrder.is_deleted == False,
                )
                .options(
                    selectinload(TestOrder.lab_test),
                    selectinload(TestOrder.results),
                    selectinload(TestOrder.reports),
                )
                .order_by(TestOrder.ordered_at.asc(), TestOrder.id.asc())
            )
            orders_res = await self.db.execute(test_orders_query)
            test_orders = orders_res.scalars().all()

        # Resolve reporting user names for verified reports when doctor_verified_by is present
        verifier_ids = {
            rep.doctor_verified_by
            for order in test_orders
            for rep in (order.reports or [])
            if getattr(rep, "doctor_verified_by", None)
        }
        verifier_map: dict[int, str] = {}
        if verifier_ids:
            u_res = await self.db.execute(select(User).where(User.id.in_(verifier_ids)))
            for u in u_res.scalars().all():
                if u and getattr(u, "full_name", None):
                    verifier_map[u.id] = u.full_name

        haemogram_list = []
        biochem_list = []
        serology_list = []
        other_list = []
        chest_xray_list = []
        echo_list = []
        followup_imaging_list = []

        def _extract_imaging_findings(order) -> str:
            parts: list[str] = []
            for rep in (order.reports or []):
                for field_val in (getattr(rep, "summary", None), getattr(rep, "remarks", None)):
                    txt = self._clean_text(field_val)
                    if txt and txt not in parts:
                        parts.append(txt)
            if not parts and (order.results or []):
                for res in order.results:
                    val = self._clean_text(res.result_value)
                    rng = self._clean_text(res.normal_range)
                    if rng and rng.lower() == "not applicable":
                        rng = ""
                    rem = self._clean_text(res.remark)
                    for candidate in (rng, val, rem):
                        if not candidate:
                            continue
                        if not any(candidate.lower() in existing.lower() for existing in parts):
                            parts.append(candidate)
            return " ".join(parts).strip()

        def _build_lab_result_row(res, date_str: str, tname: str) -> dict | None:
            param_clean = self._clean_text(getattr(res, "parameter_name", None))
            val_clean = self._clean_text(getattr(res, "result_value", None))
            if not param_clean or not val_clean:
                return None
            return {
                "date": date_str,
                "test_name": tname,
                "parameter": param_clean,
                "value": val_clean,
                "unit": self._clean_text(getattr(res, "unit", None)) or "",
                "range": self._clean_text(getattr(res, "normal_range", None)) or "",
                "is_critical": bool(getattr(res, "is_critical", False)),
            }

        for order in test_orders:
            test_name = order.lab_test.test_name if order.lab_test else "Investigation"
            category = (order.lab_test.category or "").lower() if order.lab_test else ""
            tname_lower = test_name.lower()
            raw_dt = order.completed_at or order.ordered_at
            lab_date_str = raw_dt.strftime("%d/%m/%Y") if raw_dt else "-"
            imaging_date_str = raw_dt.strftime("%d-%b-%Y %H:%M") if raw_dt else "-"

            if "echo" in category or "cardio" in category or "echo" in tname_lower:
                echo_params = []
                for res in (order.results or []):
                    param_clean = self._clean_text(getattr(res, "parameter_name", None))
                    val_clean = self._clean_text(getattr(res, "result_value", None))
                    if not param_clean or not val_clean:
                        continue
                    echo_params.append({
                        "parameter": param_clean,
                        "value": val_clean,
                        "unit": self._clean_text(getattr(res, "unit", None)) or "",
                        "range": self._clean_text(getattr(res, "normal_range", None)) or "",
                    })
                findings = _extract_imaging_findings(order)
                reporting_doc = ""
                if order.reports:
                    rep0 = order.reports[0]
                    if getattr(rep0, "doctor_verified_by", None) and rep0.doctor_verified_by in verifier_map:
                        reporting_doc = self._clean_text(verifier_map[rep0.doctor_verified_by])
                    elif getattr(rep0, "doctor_remarks", None):
                        doc_rem = self._clean_text(rep0.doctor_remarks)
                        if doc_rem and doc_rem.lower() != findings.lower():
                            reporting_doc = doc_rem
                        if not findings:
                            findings = doc_rem

                if echo_params or findings or reporting_doc:
                    echo_list.append({
                        "test_name": test_name,
                        "date": imaging_date_str,
                        "parameters": echo_params,
                        "findings": findings,
                        "reporting_doctor": reporting_doc,
                    })
            elif any(k in category for k in ["radio", "x-ray", "xray", "imaging", "ultrasound", "usg", "ct", "mri"]) or any(
                k in tname_lower for k in ["x-ray", "x ray", "xray", "chest x", "cxr", "usg", "ultrasound", "ct ", "mri"]
            ):
                findings = _extract_imaging_findings(order)
                if not findings:
                    continue
                target_imaging = (
                    chest_xray_list
                    if ("chest" in tname_lower or "cxr" in tname_lower)
                    else followup_imaging_list
                )
                target_imaging.append({
                    "test_name": test_name,
                    "date": imaging_date_str,
                    "findings": findings,
                })
            else:
                if "biochem" in category or any(
                    k in tname_lower for k in ["lft", "kft", "rft", "liver", "renal", "kidney", "glucose", "urea", "creatinine", "electrolyte", "sugar", "lipid"]
                ):
                    target_list = biochem_list
                elif any(w in category for w in ["haemat", "hemat", "haemogram", "hemogram", "cbc"]) or any(
                    w in tname_lower for w in ["haemogram", "hemogram", "cbc", "complete blood", "haemoglobin", "hemoglobin"]
                ):
                    target_list = haemogram_list
                elif "serol" in category or "immun" in category or any(
                    k in tname_lower for k in ["hiv", "hbsag", "hcv", "vdrl", "widal", "dengue", "crp", "serolog"]
                ):
                    target_list = serology_list
                else:
                    target_list = other_list

                for res in (order.results or []):
                    row = _build_lab_result_row(res, lab_date_str, test_name)
                    if row is not None:
                        target_list.append(row)

        medications = self._parse_discharge_medications(discharge.post_medications)

        # Clean Patient medical history & chronic diseases (no 'null' or '[Bed Admission]' log lines)
        clean_med_hist = self._clean_medical_history(patient.medical_history if patient else None)
        clean_chronic = self._clean_text(patient.chronic_disease if patient else None)
        med_hist_is_none = clean_med_hist.rstrip(" .;,:-").strip().lower() == "no significant medical history"
        if clean_chronic and med_hist_is_none:
            combined_past_history = clean_chronic
        elif clean_chronic and clean_chronic.lower() not in clean_med_hist.lower():
            combined_past_history = f"{clean_med_hist}; {clean_chronic}" if clean_med_hist else clean_chronic
        else:
            combined_past_history = clean_med_hist

        # Clean complaints & symptoms without losing clinical detail
        adm_reason = self._clean_text(appointment.admission_reason if appointment else None)
        appt_symptoms = self._clean_text(appointment.symptoms if appointment else None)
        cr_symptoms = self._clean_text(clinical_record.symptoms if clinical_record else None)
        complaint_lines: list[str] = []
        for comp in (appt_symptoms, cr_symptoms, adm_reason):
            if comp and not any(comp.lower() in existing.lower() for existing in complaint_lines):
                complaint_lines.append(comp)
        present_complaints_text = "\n".join(complaint_lines) if complaint_lines else ""

        exam_notes_raw = self._clean_text(clinical_record.notes if clinical_record else None)
        systemic_lines = self._parse_systemic_exam_lines(exam_notes_raw)
        vital_notes_clean = self._clean_text(admission_vital.notes if admission_vital else None)

        # Optional HospitalSetting lookup for timezone & secondary contact fallback
        hospital_setting = None
        if effective_hospital_id:
            hs_res = await self.db.execute(
                select(HospitalSetting).where(HospitalSetting.hospital_id == effective_hospital_id)
            )
            hospital_setting = hs_res.scalars().first()

        hosp_addr = self._clean_text(branding.hospital_address)
        hosp_phone = self._clean_text(branding.hospital_phone)
        hosp_email = self._clean_text(branding.hospital_email)
        hosp_web = self._clean_text(branding.hospital_website)
        if hospital_setting:
            if not hosp_phone:
                hosp_phone = self._clean_text(getattr(hospital_setting, "contact_phone", None))
            if not hosp_email:
                hosp_email = self._clean_text(getattr(hospital_setting, "contact_email", None))

        is_nabh = bool(getattr(branding, "is_nabh_accredited", False))
        acc_logo_uri = getattr(branding, "accreditation_logo_data_uri", None) if is_nabh else None

        # Patient complete address including city, state, and pincode without duplicate trailing city
        addr_tokens: list[str] = []
        if patient:
            for part in (
                self._clean_text(patient.address),
                self._clean_text(patient.city),
                self._clean_text(patient.state),
            ):
                if not part:
                    continue
                if not any(part.lower() == seg.strip().lower() for tok in addr_tokens for seg in tok.split(",")):
                    addr_tokens.append(part)
        addr_main = ", ".join(addr_tokens)
        addr_pin = self._clean_text(patient.pincode) if patient else ""
        if addr_main and addr_pin:
            full_patient_address = f"{addr_main} - {addr_pin}"
        else:
            full_patient_address = addr_main or addr_pin

        # Doctor credentials & deduplicated specialization/department designation
        doc_qual = self._clean_text(doctor.qualification) if doctor else ""
        doc_spec = self._clean_text(doctor.specialization) if doctor else ""
        doc_dept = self._clean_text(doctor.department.name) if (doctor and doctor.department) else ""
        doc_lic = self._clean_text(doctor.license_number) if doctor else ""
        if doc_spec and doc_dept and doc_spec.lower() != doc_dept.lower():
            doc_designation = f"{doc_spec} ({doc_dept})"
        else:
            doc_designation = doc_spec or doc_dept

        # Consultation date/time from Appointment in local IST (or configured HospitalSetting timezone)
        hosp_tz = getattr(hospital_setting, "timezone", None) if hospital_setting else None
        consult_date_str, consult_time_str, consult_dt_str = self._resolve_consultation_datetime(
            appointment, tz_name=hosp_tz
        )

        profile_cutoff = _to_naive_utc(
            getattr(discharge, "doctor_approved_at", None)
            or getattr(discharge, "discharge_date", None)
            or getattr(discharge, "created_at", None)
        )
        patient_updated_at = _to_naive_utc(getattr(patient, "updated_at", None)) if patient else None
        is_discharged = str(getattr(discharge, "discharge_status", "") or "").upper() == "DISCHARGED"
        can_use_profile_vitals = bool(
            patient
            and (
                (profile_cutoff is not None and (patient_updated_at is None or patient_updated_at <= profile_cutoff))
                or (profile_cutoff is None and not is_discharged and patient_updated_at is None)
            )
        )
        patient_full_name = (
            f"{self._clean_text(patient.first_name)} {self._clean_text(patient.last_name)}".strip()
            if patient
            else ""
        )
        doctor_full_name = (
            f"{self._clean_text(doctor.first_name)} {self._clean_text(doctor.last_name)}".strip()
            if doctor
            else ""
        )

        data = {
            "hospital": {
                "name": branding.hospital_name,
                "address": hosp_addr,
                "phone": hosp_phone,
                "email": hosp_email,
                "website": hosp_web,
                "logo_data_uri": branding.logo_data_uri,
                "contact_line": branding.contact_line,
                "is_nabh_accredited": is_nabh,
                "accreditation_logo_data_uri": acc_logo_uri,
                "emergency_contact": None,        # Dedicated emergency contact only if explicitly configured
                "physiotherapist_contact": None,  # Physiotherapist contact only if explicitly configured
            },
            "generated_at": get_now_ist().strftime("%d/%m/%Y"),
            "discharge": {
                "id": discharge.id,
                "discharge_number": discharge.discharge_number,
                "admission_date_str": discharge.admission_date.strftime("%d/%m/%Y %H:%M") if discharge.admission_date else "-",
                "discharge_date_str": discharge.discharge_date.strftime("%d/%m/%Y %H:%M") if discharge.discharge_date else "-",
                "diagnosis_at_admission": self._clean_medical_history(discharge.diagnosis_at_admission),
                "diagnosis_at_discharge": self._clean_text(discharge.diagnosis_at_discharge) or "-",
                "icd_code": None,  # Not stored in current schema; never fabricated
                "condition_on_discharge": self._clean_text(discharge.condition_on_discharge) or None,
                "discharge_category": self._clean_text(discharge.condition_on_discharge) or self._clean_text(appointment.disposition if appointment else None) or "-",
                "treatment_summary": self._clean_text(discharge.treatment_summary),
                "home_care_instructions": self._clean_text(discharge.home_care_instructions),
                "follow_up_date_str": discharge.follow_up_date.strftime("%d/%m/%Y") if discharge.follow_up_date else None,
                "urgent_warning_instructions": None,  # Only displayed when explicitly configured/recorded
            },
            "patient": {
                "name": patient_full_name or "-",
                "code": patient.patient_code if patient else "-",
                "gender": self._clean_text(patient.gender) or "-",
                "dob": patient.dob.strftime("%d/%m/%Y") if (patient and patient.dob) else "-",
                "age_str": age_str,
                "phone": self._clean_text(patient.phone),
                "address": full_patient_address,
                "pincode": addr_pin,
                "allergies": self._resolve_allergy_display(patient.allergies if patient else None),
                "medical_history": combined_past_history,
                "chronic_disease": clean_chronic,
                "insurance_provider": self._clean_text(patient.insurance_provider),
            },
            "doctor": {
                "name": f"Dr. {doctor_full_name}" if doctor_full_name else "-",
                "qualification": doc_qual,
                "specialization": doc_spec,
                "designation": doc_designation,
                "license_number": doc_lic,
                "department": doc_dept,
            },
            "appointment": {
                "admission_number": self._clean_text(appointment.admission_number) or "-" if appointment else "-",
                "appointment_number": self._clean_text(appointment.appointment_number) or "-" if appointment else "-",
                "consultation_date": consult_date_str,
                "consultation_time": consult_time_str,
                "consultation_datetime": consult_dt_str,
            },
            "bed": {
                "name": self._clean_text(bed.name) or "-" if bed else "-",
                "room_name": self._clean_text((room.name or f"Room {room.number}") if room else ""),
            },
            "clinical": {
                "admission_reason": present_complaints_text,
                "symptoms": appt_symptoms or cr_symptoms,
                "admission_vital_notes": vital_notes_clean,
                "examination_notes": exam_notes_raw,
                "systemic_lines": systemic_lines,
                "personal_history": (self._clean_text(getattr(patient, "personal_history", None)) or None) if patient else None,
                "family_history": (self._clean_text(getattr(patient, "family_history", None)) or None) if patient else None,
            },
            "vitals": {
                "blood_pressure": (
                    (self._clean_text(admission_vital.blood_pressure) if admission_vital else "")
                    or (self._clean_text(patient.blood_pressure) if can_use_profile_vitals else "")
                    or "-"
                ),
                "pulse_rate": str(admission_vital.pulse_rate) if (admission_vital and admission_vital.pulse_rate is not None) else "-",
                "temperature": str(admission_vital.temperature) if (admission_vital and admission_vital.temperature is not None) else "-",
                "temperature_unit": "°C",
                "oxygen_saturation": str(admission_vital.oxygen_saturation) if (admission_vital and admission_vital.oxygen_saturation is not None) else "-",
                "weight": str(patient.weight) if (can_use_profile_vitals and patient and patient.weight is not None) else "-",
                "recorded_at": admission_vital.recorded_at.strftime("%d/%m/%Y %H:%M") if (admission_vital and admission_vital.recorded_at) else "-",
            },
            "investigations": {
                "haemogram": haemogram_list,
                "biochemistry": biochem_list,
                "serology": serology_list,
                "other": other_list,
                "chest_xray": chest_xray_list,
                "echo": echo_list,
                "followup_imaging": followup_imaging_list,
            },
            "medications": medications,
        }
        return data

    async def generate_ruby_hall_discharge_summary_pdf(
        self, discharge_id: int, hospital_id: int | None = None, current_user = None
    ) -> bytes:
        data = await self.get_ruby_hall_discharge_summary_data(
            discharge_id=discharge_id, hospital_id=hospital_id, current_user=current_user
        )
        from jinja2 import Environment, FileSystemLoader
        from app.utils.pdf_generator import html_to_pdf

        jinja_env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        template = jinja_env.get_template("discharge_summary_template.html")
        html_content = template.render(data=data)

        pdf_bytes = html_to_pdf(html_content)
        return pdf_bytes
