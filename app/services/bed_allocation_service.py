import io
from typing import Any, List, Optional
from fastapi import HTTPException
from sqlalchemy import desc, select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import (
    AdmissionStatus,
    AppointmentStatus,
    AppointmentType,
    BedStatus,
    PatientStatus,
)
from app.core.exceptions import BadRequestException, NotFoundException, ConflictException
from app.models.appointment_model import Appointment
from app.models.bed_allocation_model import Floor, Room, Bed, BedActivityLog
from app.models.patient_model import Patient
from app.repositories.bed_allocation_repository import BedAllocationRepository
from app.schemas.bed_allocation_schema import (
    FloorCreate,
    FloorUpdate,
    RoomCreate,
    RoomUpdate,
    BedCreate,
    BedUpdate,
    BedAllocationRequest,
    BedReleaseRequest,
    BedTransferRequest,
    BedAnalyticsSummaryResponse,
    ICUAnalyticsResponse,
    BedExportResponse,
)
from app.utils.helpers import format_datetime_ist_12h, generate_admission_number, utc_now


class BedAllocationService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = BedAllocationRepository(db)

    # Floor Services
    async def get_floor(self, floor_id: int, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Floor:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        floor = await self.repo.get_floor_by_id(floor_id, hospital_id=target_hospital_id)
        if not floor:
            raise NotFoundException("Floor not found")
        for room in floor.rooms:
            for bed in room.beds:
                if bed.patient and getattr(bed.patient, "is_deleted", False):
                    bed.status = "Available"
                    bed.patient_id = None
                    bed.patient = None
                    bed.allocation_time = None
                    bed.admission_date = None
        return floor

    async def list_floors(
        self,
        status: Optional[str] = None,
        floor_id: Optional[int] = None,
        floor_number: Optional[int] = None,
        floor_type: Optional[str] = None,
        room_id: Optional[int] = None,
        room_number: Optional[int] = None,
        room_type: Optional[str] = None,
        current_user: Any | None = None,
    ) -> List[Floor]:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        floors = await self.repo.list_floors(
            floor_id=floor_id,
            floor_number=floor_number,
            floor_type=floor_type,
            hospital_id=hospital_id,
        )

        status_clean = status.strip().lower() if status else None
        room_type_clean = room_type.strip().lower() if room_type else None

        filtered_floors = []
        for floor in floors:
            matching_rooms = []
            for room in floor.rooms:
                if room_id is not None and room.id != room_id:
                    continue
                if room_number is not None and room.number != room_number:
                    continue
                if room_type_clean is not None and (room.type or "").strip().lower() != room_type_clean:
                    continue

                matching_beds = []
                for bed in room.beds:
                    if bed.patient and getattr(bed.patient, "is_deleted", False):
                        bed.status = "Available"
                        bed.patient_id = None
                        bed.patient = None
                        bed.allocation_time = None
                        bed.admission_date = None

                    if status_clean is not None:
                        if (bed.status or "").strip().lower() != status_clean:
                            continue

                    matching_beds.append(bed)

                if status_clean is not None:
                    if matching_beds:
                        room.beds = matching_beds
                        matching_rooms.append(room)
                else:
                    room.beds = matching_beds
                    matching_rooms.append(room)

            if room_id is not None or room_number is not None or room_type_clean is not None or status_clean is not None:
                if matching_rooms:
                    floor.rooms = matching_rooms
                    filtered_floors.append(floor)
            else:
                floor.rooms = matching_rooms
                filtered_floors.append(floor)

        return filtered_floors

    async def create_floor(self, data: FloorCreate, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Floor:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for floor creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        existing = await self.repo.get_floor_by_number(data.number, hospital_id=hospital_id)
        if existing:
            raise ConflictException(f"Floor number {data.number} already exists")

        floor = Floor(
            number=data.number,
            name=data.name,
            type=data.type,
            description=data.description,
            hospital_id=hospital_id,
        )
        floor = await self.repo.create_floor(floor)

        if data.rooms:
            for r_data in data.rooms:
                room = Room(
                    floor_id=floor.id,
                    number=r_data.number,
                    name=r_data.name,
                    type=r_data.type,
                    capacity=r_data.capacity,
                    description=r_data.description,
                    hospital_id=hospital_id,
                )
                room = await self.repo.create_room(room)
                # Auto-create beds up to room capacity
                for i in range(1, room.capacity + 1):
                    bed = Bed(
                        room_id=room.id,
                        name=f"Bed {i}",
                        type=room.type,
                        status="Available",
                        hospital_id=hospital_id,
                    )
                    await self.repo.create_bed(bed)

        return await self.get_floor(floor.id, current_user=current_user)

    async def update_floor(self, floor_id: int, data: FloorUpdate, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Floor:
        from app.core.dependencies import validate_tenant_body_match
        floor = await self.get_floor(floor_id, current_user=current_user, hospital_id=hospital_id)
        effective_hospital_id = hospital_id or floor.hospital_id
        if getattr(data, "hospital_id", None) is not None and effective_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, effective_hospital_id)

        if data.number is not None and data.number != floor.number:
            existing = await self.repo.get_floor_by_number(data.number, hospital_id=floor.hospital_id)
            if existing:
                raise ConflictException(f"Floor number {data.number} already exists")
            floor.number = data.number

        if data.name is not None:
            floor.name = data.name
        if data.type is not None:
            floor.type = data.type
        if data.description is not None:
            floor.description = data.description

        await self.db.flush()
        log = BedActivityLog(
            type="crud",
            message=f"Updated floor {floor.name} (Number: {floor.number}).",
            floor_id=floor.id,
            hospital_id=floor.hospital_id,
        )
        await self.repo.create_activity_log(log)
        return await self.get_floor(floor.id, current_user=current_user, hospital_id=effective_hospital_id)

    async def delete_floor(self, floor_id: int, current_user: Optional[Any] = None, hospital_id: int | None = None) -> None:
        floor = await self.get_floor(floor_id, current_user=current_user, hospital_id=hospital_id)

        for room in floor.rooms:
            for bed in room.beds:
                if bed.status == "Occupied":
                    raise BadRequestException("Cannot delete floor because it contains occupied beds.")

        log = BedActivityLog(
            type="crud",
            message=f"Deleted floor {floor.name} (Number: {floor.number}).",
            floor_id=floor.id,
            hospital_id=floor.hospital_id,
        )
        await self.repo.create_activity_log(log)

        await self.repo.delete_floor(floor)

    # Room Services
    async def get_room(self, room_id: int, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Room:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        room = await self.repo.get_room_by_id(room_id, hospital_id=target_hospital_id)
        if not room:
            raise NotFoundException("Room not found")
        for bed in room.beds:
            if bed.patient and getattr(bed.patient, "is_deleted", False):
                bed.status = "Available"
                bed.patient_id = None
                bed.patient = None
                bed.allocation_time = None
                bed.admission_date = None
        return room

    async def create_room(self, floor_id: int, data: RoomCreate, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Room:
        from app.core.dependencies import validate_tenant_body_match
        floor = await self.get_floor(floor_id, current_user=current_user, hospital_id=hospital_id)
        effective_hospital_id = hospital_id or floor.hospital_id
        if getattr(data, "hospital_id", None) is not None and effective_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, effective_hospital_id)

        existing = await self.repo.get_room_by_number(floor_id, data.number, hospital_id=effective_hospital_id)
        if existing:
            raise ConflictException(f"Room number {data.number} already exists on floor {floor.name}")

        room = Room(
            floor_id=floor_id,
            number=data.number,
            name=data.name,
            type=data.type,
            capacity=data.capacity,
            description=data.description,
            hospital_id=effective_hospital_id,
        )
        room = await self.repo.create_room(room)

        for i in range(1, room.capacity + 1):
            bed = Bed(
                room_id=room.id,
                name=f"Bed {i}",
                type=room.type,
                status="Available",
                hospital_id=effective_hospital_id,
            )
            await self.repo.create_bed(bed)

        log = BedActivityLog(
            type="crud",
            message=f"Created room {room.name} under floor {floor.name}.",
            floor_id=floor_id,
            room_id=room.id,
            hospital_id=effective_hospital_id,
        )
        await self.repo.create_activity_log(log)

        return await self.get_room(room.id, current_user=current_user, hospital_id=effective_hospital_id)

    async def update_room(self, room_id: int, data: RoomUpdate, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Room:
        from app.core.dependencies import validate_tenant_body_match
        room = await self.get_room(room_id, current_user=current_user, hospital_id=hospital_id)
        effective_hospital_id = hospital_id or room.hospital_id
        if getattr(data, "hospital_id", None) is not None and effective_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, effective_hospital_id)

        if data.number is not None and data.number != room.number:
            existing = await self.repo.get_room_by_number(room.floor_id, data.number, hospital_id=room.hospital_id)
            if existing:
                raise ConflictException(f"Room number {data.number} already exists on this floor")
            room.number = data.number

        if data.name is not None:
            room.name = data.name
        if data.type is not None:
            room.type = data.type
        if data.description is not None:
            room.description = data.description

        if data.capacity is not None:
            room.capacity = data.capacity

        await self.db.flush()

        log = BedActivityLog(
            type="crud",
            message=f"Updated room {room.name} under floor {room.floor.name if room.floor else ''}.",
            floor_id=room.floor_id,
            room_id=room.id,
            hospital_id=room.hospital_id,
        )
        await self.repo.create_activity_log(log)

        return await self.get_room(room.id, current_user=current_user, hospital_id=effective_hospital_id)

    async def delete_room(self, room_id: int, current_user: Optional[Any] = None, hospital_id: int | None = None) -> None:
        room = await self.get_room(room_id, current_user=current_user, hospital_id=hospital_id)

        for bed in room.beds:
            if bed.status == "Occupied":
                raise BadRequestException("Cannot delete room because it contains occupied beds.")

        log = BedActivityLog(
            type="crud",
            message=f"Deleted room {room.name} under floor {room.floor.name if room.floor else ''}.",
            floor_id=room.floor_id,
            room_id=room.id,
            hospital_id=room.hospital_id,
        )
        await self.repo.create_activity_log(log)

        await self.repo.delete_room(room)

    # Bed Services
    async def get_bed(self, bed_id: int, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Bed:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        bed = await self.repo.get_bed_by_id(bed_id, hospital_id=target_hospital_id)
        if not bed:
            raise NotFoundException("Bed not found")
        if bed.patient and getattr(bed.patient, "is_deleted", False):
            bed.status = "Available"
            bed.patient_id = None
            bed.patient = None
            bed.allocation_time = None
            bed.admission_date = None
        return bed

    async def list_beds(
        self,
        status: Optional[str] = None,
        bed_type: Optional[str] = None,
        room_id: Optional[int] = None,
        floor_id: Optional[int] = None,
        current_user: Any | None = None,
    ) -> List[Bed]:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        beds = await self.repo.list_beds(
            status=status,
            bed_type=bed_type,
            room_id=room_id,
            floor_id=floor_id,
            hospital_id=hospital_id,
        )
        for bed in beds:
            if bed.patient and getattr(bed.patient, "is_deleted", False):
                bed.status = "Available"
                bed.patient_id = None
                bed.patient = None
                bed.allocation_time = None
                bed.admission_date = None
        return beds

    async def create_bed(self, room_id: int, data: BedCreate, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Bed:
        from app.core.dependencies import validate_tenant_body_match
        room = await self.get_room(room_id, current_user=current_user, hospital_id=hospital_id)
        effective_hospital_id = hospital_id or room.hospital_id
        if getattr(data, "hospital_id", None) is not None and effective_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, effective_hospital_id)

        if len(room.beds) >= room.capacity:
            room.capacity = len(room.beds) + 1

        existing = await self.repo.get_bed_by_name(room_id, data.name, hospital_id=room.hospital_id)
        if existing:
            raise ConflictException(f"Bed name '{data.name}' already exists in this room")

        bed = Bed(
            room_id=room_id,
            name=data.name,
            type=data.type,
            status=data.status or "Available",
            hospital_id=room.hospital_id,
        )
        bed = await self.repo.create_bed(bed)

        log = BedActivityLog(
            type="crud",
            message=f"Created bed {bed.name} in room {room.name}.",
            floor_id=room.floor_id,
            room_id=room.id,
            bed_id=bed.id,
            hospital_id=room.hospital_id,
        )
        await self.repo.create_activity_log(log)

        return await self.get_bed(bed.id, current_user=current_user, hospital_id=effective_hospital_id)

    async def update_bed(self, bed_id: int, data: BedUpdate, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Bed:
        from app.core.dependencies import validate_tenant_body_match
        bed = await self.get_bed(bed_id, current_user=current_user, hospital_id=hospital_id)
        effective_hospital_id = hospital_id or bed.hospital_id
        if getattr(data, "hospital_id", None) is not None and effective_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, effective_hospital_id)

        if data.name is not None and data.name != bed.name:
            existing = await self.repo.get_bed_by_name(bed.room_id, data.name, hospital_id=bed.hospital_id)
            if existing:
                raise ConflictException(f"Bed name '{data.name}' already exists in this room")
            bed.name = data.name

        if data.type is not None:
            bed.type = data.type

        if data.status is not None:
            is_occupied = (bed.patient_id is not None) or (bed.status == "Occupied")
            if is_occupied and data.status != bed.status:
                raise ConflictException("Cannot change bed status while the bed is occupied.")
            if data.status == "Occupied" and not bed.patient_id:
                raise BadRequestException("Cannot set bed status to Occupied without an associated patient.")
            bed.status = data.status

        await self.db.flush()

        log = BedActivityLog(
            type="crud",
            message=f"Updated bed {bed.name} details (Status: {bed.status}).",
            floor_id=bed.room.floor_id if bed.room else None,
            room_id=bed.room_id,
            bed_id=bed.id,
            patient_id=bed.patient_id,
            hospital_id=bed.hospital_id,
        )
        await self.repo.create_activity_log(log)

        return await self.get_bed(bed.id, current_user=current_user, hospital_id=effective_hospital_id)

    async def delete_bed(self, bed_id: int, current_user: Optional[Any] = None, hospital_id: int | None = None) -> None:
        bed = await self.get_bed(bed_id, current_user=current_user, hospital_id=hospital_id)

        if bed.status == "Occupied":
            raise BadRequestException("Cannot delete bed because it is currently occupied.")

        log = BedActivityLog(
            type="crud",
            message=f"Deleted bed {bed.name} from room {bed.room.name if bed.room else ''}.",
            floor_id=bed.room.floor_id if bed.room else None,
            room_id=bed.room_id,
            bed_id=bed.id,
            hospital_id=bed.hospital_id,
        )
        await self.repo.create_activity_log(log)

        await self.repo.delete_bed(bed)

    # Patient Services
    async def get_patient(self, patient_id: int, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Patient:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        patient = await self.repo.get_patient_by_id(patient_id, hospital_id=target_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")
        return patient

    # Bed Allocation Operations
    async def allocate_bed(self, bed_id: int, data: BedAllocationRequest, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Bed:
        from app.core.dependencies import validate_tenant_body_match
        bed = await self.get_bed(bed_id, current_user=current_user, hospital_id=hospital_id)
        effective_hospital_id = hospital_id or bed.hospital_id
        if getattr(data, "hospital_id", None) is not None and effective_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, effective_hospital_id)

        if bed.status != "Available":
            if bed.status == "Occupied":
                raise BadRequestException("Bed is already occupied")
            raise BadRequestException(f"Bed {bed.name} is not available. Current status: {bed.status}.")

        appointment = None
        patient = None

        if getattr(data, "appointmentId", None):
            stmt = select(Appointment).where(
                Appointment.id == data.appointmentId
            )
            if effective_hospital_id is not None:
                stmt = stmt.where(Appointment.hospital_id == effective_hospital_id)
            res = await self.db.execute(stmt)
            appointment = res.scalar_one_or_none()
            if not appointment:
                raise NotFoundException(
                    f"Appointment {data.appointmentId} not found."
                )
            if getattr(data, "patientId", None) and appointment.patient_id != data.patientId:
                raise BadRequestException(
                    f"Appointment {data.appointmentId} does not belong to patient {data.patientId}."
                )
            patient = await self.get_patient(appointment.patient_id, current_user=current_user, hospital_id=effective_hospital_id)
        elif getattr(data, "patientId", None):
            patient = await self.get_patient(data.patientId, current_user=current_user, hospital_id=effective_hospital_id)
        else:
            raise BadRequestException("Either patientId or appointmentId must be provided.")

        if bed.hospital_id is not None and patient.hospital_id is not None and bed.hospital_id != patient.hospital_id:
            raise BadRequestException("Cannot allocate bed: Patient and Bed belong to different hospitals.")

        from app.core.guards.provisional_patient_guard import verify_patient_not_provisional
        verify_patient_not_provisional(patient)

        if patient.status == PatientStatus.INACTIVE:
            raise BadRequestException(
                "Cannot allocate a bed to an inactive patient. Please activate the patient first."
            )
        from datetime import datetime as dt, timezone as tz, timedelta
        ist_tz = tz(timedelta(hours=5, minutes=30))
        admission_dt = data.admissionDate
        if admission_dt.tzinfo is None:
            admission_dt = admission_dt.replace(tzinfo=tz.utc)
        admission_date_ist = admission_dt.astimezone(ist_tz).date()
        current_date_ist = dt.now(ist_tz).date()

        if admission_date_ist < current_date_ist:
            raise BadRequestException("Admission date cannot be in the past.")

        if not appointment:
            # 1. Search for appointment where admission was recommended or admitted with IPD or Emergency type
            stmt = (
                select(Appointment)
                .where(
                    Appointment.patient_id == patient.id,
                    (
                        (Appointment.appointment_type.in_([AppointmentType.IPD.value, AppointmentType.EMERGENCY.value, "IPD", "Emergency", "emergency"]))
                        | (Appointment.admission_recommended == True)
                        | (Appointment.admission_status.in_([AdmissionStatus.ADMIT_RECOMMENDED, AdmissionStatus.ADMITTED]))
                        | (Appointment.appointment_status.in_([AppointmentStatus.ADMIT_RECOMMENDED, AppointmentStatus.ADMITTED]))
                    )
                )
            )
            if effective_hospital_id is not None:
                stmt = stmt.where(Appointment.hospital_id == effective_hospital_id)
            stmt = stmt.order_by(desc(Appointment.id)).limit(1)
            res = await self.db.execute(stmt)
            appointment = res.scalar_one_or_none()

            # 2. Fallback to latest IPD or Emergency appointment
            if not appointment:
                stmt = (
                    select(Appointment)
                    .where(
                        Appointment.patient_id == patient.id,
                        Appointment.appointment_type.in_([AppointmentType.IPD.value, AppointmentType.EMERGENCY.value, "IPD", "Emergency", "emergency"]),
                    )
                )
                if effective_hospital_id is not None:
                    stmt = stmt.where(Appointment.hospital_id == effective_hospital_id)
                stmt = stmt.order_by(desc(Appointment.id)).limit(1)
                res = await self.db.execute(stmt)
                appointment = res.scalar_one_or_none()

            # 3. Fallback to latest appointment if no recommended appointment found
            if not appointment:
                stmt = (
                    select(Appointment)
                    .where(Appointment.patient_id == patient.id)
                )
                if effective_hospital_id is not None:
                    stmt = stmt.where(Appointment.hospital_id == effective_hospital_id)
                stmt = stmt.order_by(desc(Appointment.id)).limit(1)
                res = await self.db.execute(stmt)
                appointment = res.scalar_one_or_none()

        if not appointment:
            raise NotFoundException(
                "No appointment found for this patient."
            )

        # Business Rule Validations
        # Check 1: Appointment Type MUST be IPD or Emergency
        appt_type_raw = appointment.appointment_type or ""
        appt_type_norm = appt_type_raw.strip().upper()
        valid_bed_types = (AppointmentType.IPD.value.upper(), AppointmentType.EMERGENCY.value.upper())
        if appt_type_norm not in valid_bed_types:
            if appointment.admission_recommended or (appointment.admission_status or "").strip().lower() in ("admit recommended", "admit_recommended"):
                appointment.appointment_type = AppointmentType.IPD.value
                appt_type_norm = AppointmentType.IPD.value
            else:
                if appt_type_raw.strip().lower() in ("follow-up", "followup", "follow up"):
                    raise BadRequestException(
                        "Bed allocation is not allowed for Follow-up appointments. "
                        "Bed allocation is permitted ONLY when the appointment type is IPD or Emergency and admission has been recommended."
                    )
                elif appt_type_norm == AppointmentType.OPD.value.upper():
                    raise BadRequestException(
                        "Bed allocation is not allowed for OPD appointments. "
                        "Bed allocation is permitted ONLY when the appointment type is IPD or Emergency and admission has been recommended."
                    )
                else:
                    raise BadRequestException(
                        f"Bed allocation is only allowed for IPD or Emergency appointments. Current appointment type: {appointment.appointment_type or 'None'}."
                    )

        status_norm = (appointment.appointment_status or "").strip().lower()
        adm_status_norm = (appointment.admission_status or "").strip().lower()

        # Check 2: Appointment & Admission Status Cancellation / Discharge Check
        if status_norm == "cancelled" or adm_status_norm == "cancelled":
            raise BadRequestException("Cannot allocate bed for a cancelled appointment or admission.")

        if status_norm == "discharged" or adm_status_norm == "discharged":
            raise BadRequestException("Cannot allocate bed for an already discharged patient.")

        # Check 3: Admission Recommendation & Record State
        is_explicitly_not_rec = adm_status_norm in ("not recommended", "not_recommended")
        is_term = adm_status_norm in ("cancelled", "discharged") or status_norm in ("cancelled", "discharged")

        is_admission_valid = (
            bool(appointment.admission_recommended)
            or adm_status_norm in ("admit recommended", "admit_recommended", "admitted")
            or status_norm in ("admit recommended", "admit_recommended", "admitted")
            or (appt_type_norm in valid_bed_types and not is_explicitly_not_rec and not is_term)
        ) and not is_explicitly_not_rec and not is_term

        if not is_admission_valid:
            raise BadRequestException(
                "Bed allocation requires a valid admission recommendation. "
                "Admission has not been recommended or created for this appointment."
            )

        # Check 4: Check-in / Pending Check
        if status_norm == "pending":
            raise BadRequestException(
                "Cannot allocate bed for a pending appointment. Please confirm and check in the patient first."
            )

        if status_norm in ("no show", "no_show"):
            raise BadRequestException("Cannot allocate bed for a no-show appointment.")

        # Execute Bed Allocation
        appointment.admission_status = AdmissionStatus.ADMITTED
        appointment.appointment_type = "IPD"
        appointment.queue_status = "COMPLETED"
        appointment.appointment_type = AppointmentType.IPD.value
        appointment.admission_recommended = True
        appointment.admission_number = appointment.admission_number or generate_admission_number()
        if status_norm in ("admit recommended", "admit_recommended", "confirmed"):
            appointment.appointment_status = AppointmentStatus.COMPLETED

        bed.status = BedStatus.OCCUPIED.value
        bed.patient_id = patient.id
        bed.patient = patient
        bed.allocation_time = utc_now()
        bed.admission_date = data.admissionDate

        floor_name = bed.room.floor.name if bed.room and bed.room.floor else ''
        admission_note = f"\n[Bed Admission]: Admitted to Bed {bed.name} (Room: {bed.room.name if bed.room else ''}, Floor: {floor_name}) on {data.admissionDate.strftime('%Y-%m-%d')}. Notes: {data.notes or 'None'}"
        patient.medical_history = f"{patient.medical_history or ''}{admission_note}".strip()

        await self.db.flush()

        log = BedActivityLog(
            type="allocation",
            message=f"Patient {patient.first_name} {patient.last_name} admitted and allocated to Bed {bed.name} (Room: {bed.room.name if bed.room else ''}).",
            floor_id=bed.room.floor_id if bed.room else None,
            room_id=bed.room_id,
            bed_id=bed.id,
            patient_id=patient.id,
            hospital_id=bed.hospital_id,
        )
        await self.repo.create_activity_log(log)

        try:
            from app.models.doctor_model import Doctor
            from app.services.notification_service import NotificationService

            notif_service = NotificationService(self.db)

            # Notify Patient
            if patient.user_id:
                await notif_service.dispatch_notification(
                    user_id=patient.user_id,
                    title="Patient Admission",
                    message=f"You have been admitted to Bed {bed.name} on Floor: {floor_name}.",
                    notification_type="PATIENT_ADMISSION",
                    reference_type="BED_ALLOCATION",
                    reference_id=bed.id,
                    priority="HIGH",
                    email=patient.email,
                    phone=patient.phone,
                )

            # Notify Doctor
            if appointment and appointment.doctor_id:
                doc_user_id = await self.db.scalar(
                    select(Doctor.user_id).where(Doctor.id == appointment.doctor_id)
                )
                if doc_user_id:
                    await notif_service.dispatch_notification(
                        user_id=doc_user_id,
                        title="Patient Admission",
                        message=f"Your patient {patient.first_name} {patient.last_name} has been admitted to Bed {bed.name}.",
                        notification_type="PATIENT_ADMISSION",
                        reference_type="BED_ALLOCATION",
                        reference_id=bed.id,
                        priority="HIGH",
                        email=None,
                        phone=None,
                    )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch admission notification: %s", exc)

        return await self.get_bed(bed.id, current_user=current_user)

    async def release_bed(self, bed_id: int, data: BedReleaseRequest, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Bed:
        bed = await self.get_bed(bed_id, current_user=current_user, hospital_id=hospital_id)
        effective_hospital_id = hospital_id or bed.hospital_id
        if bed.status != "Occupied" or not bed.patient_id:
            raise BadRequestException(f"Bed {bed.name} is not currently occupied.")

        patient = await self.get_patient(bed.patient_id, current_user=current_user, hospital_id=effective_hospital_id)

        floor_name = bed.room.floor.name if bed.room and bed.room.floor else ''
        room_name = bed.room.name if bed.room else ''
        discharge_note = f"\n[Bed Discharge]: Discharged from Bed {bed.name} (Room: {room_name}, Floor: {floor_name}) on {utc_now().strftime('%Y-%m-%d')}. Discharge Notes: {data.dischargeNotes or 'None'}"
        patient.medical_history = f"{patient.medical_history or ''}{discharge_note}".strip()

        floor_id = bed.room.floor_id if bed.room else None
        room_id = bed.room_id
        patient_id = patient.id

        bed.status = "Available"
        bed.patient_id = None
        bed.patient = None
        bed.allocation_time = None
        bed.admission_date = None

        from app.models.appointment_model import Appointment
        from app.core.constants import AdmissionStatus
        from sqlalchemy import select, desc
        app_stmt = (
            select(Appointment)
            .where(
                Appointment.patient_id == patient_id,
                Appointment.admission_status == AdmissionStatus.ADMITTED,
            )
            .order_by(desc(Appointment.id))
            .limit(1)
        )
        app_res = await self.db.execute(app_stmt)
        patient_app = app_res.scalar_one_or_none()
        if patient_app:
            patient_app.admission_status = AdmissionStatus.DISCHARGED

        from app.models.nurse_model import NursePatientAssignment
        from sqlalchemy import update
        await self.db.execute(
            update(NursePatientAssignment)
            .where(
                NursePatientAssignment.patient_id == patient_id,
                NursePatientAssignment.status == "Active",
            )
            .values(status="Inactive", patient_status="Discharged")
        )

        await self.db.flush()

        log = BedActivityLog(
            type="release",
            message=f"Patient {patient.first_name} {patient.last_name} discharged and released from Bed {bed.name}.",
            floor_id=floor_id,
            room_id=room_id,
            bed_id=bed.id,
            patient_id=patient_id,
            hospital_id=bed.hospital_id,
        )
        await self.repo.create_activity_log(log)

        try:
            from app.models.appointment_model import Appointment
            from app.models.doctor_model import Doctor
            from app.services.notification_service import NotificationService
            from sqlalchemy import select, desc

            notif_service = NotificationService(self.db)

            # Notify Patient
            if patient.user_id:
                await notif_service.dispatch_notification(
                    user_id=patient.user_id,
                    title="Patient Discharge",
                    message=f"You have been discharged from Bed {bed.name}. Please follow your discharge instructions.",
                    notification_type="PATIENT_DISCHARGE",
                    reference_type="BED_ALLOCATION",
                    reference_id=bed.id,
                    priority="NORMAL",
                    email=patient.email,
                    phone=patient.phone,
                )

            # Lookup Doctor
            stmt = (
                select(Appointment)
                .where(Appointment.patient_id == patient.id)
                .order_by(desc(Appointment.appointment_date), desc(Appointment.appointment_time))
                .limit(1)
            )
            res = await self.db.execute(stmt)
            appointment = res.scalar_one_or_none()

            if appointment and appointment.doctor_id:
                doc_user_id = await self.db.scalar(
                    select(Doctor.user_id).where(Doctor.id == appointment.doctor_id)
                )
                if doc_user_id:
                    await notif_service.dispatch_notification(
                        user_id=doc_user_id,
                        title="Patient Discharge",
                        message=f"Your patient {patient.first_name} {patient.last_name} has been discharged from Bed {bed.name}.",
                        notification_type="PATIENT_DISCHARGE",
                        reference_type="BED_ALLOCATION",
                        reference_id=bed.id,
                        priority="NORMAL",
                        email=None,
                        phone=None,
                    )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch discharge notification: %s", exc)

        return await self.get_bed(bed.id, current_user=current_user)

    async def transfer_bed(self, data: BedTransferRequest, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Bed:
        from app.core.dependencies import validate_tenant_body_match
        if data.sourceBedId == data.targetBedId:
            raise BadRequestException("Source and target beds cannot be the same.")

        if getattr(data, "hospital_id", None) is not None and hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, hospital_id)

        source_bed = await self.get_bed(data.sourceBedId, current_user=current_user, hospital_id=hospital_id)
        if source_bed.status == "Maintenance":
            raise BadRequestException(f"Source bed '{source_bed.name}' is under maintenance.")
        elif source_bed.status == "Cleaning":
            raise BadRequestException(f"Source bed '{source_bed.name}' is currently under cleaning.")
        elif source_bed.status in ("Inactive", "Blocked", "Unavailable", "Reserved"):
            raise BadRequestException(f"Source bed '{source_bed.name}' is currently unavailable.")
        elif source_bed.status != "Occupied" or not source_bed.patient_id:
            raise BadRequestException(f"Source bed '{source_bed.name}' is not occupied.")

        target_bed = await self.get_bed(data.targetBedId, current_user=current_user, hospital_id=hospital_id)
        if source_bed.hospital_id is not None and target_bed.hospital_id is not None and source_bed.hospital_id != target_bed.hospital_id:
            raise BadRequestException("Cannot transfer bed across different hospitals.")

        if target_bed.status == "Occupied":
            raise BadRequestException(f"Target bed '{target_bed.name}' is already occupied.")
        elif target_bed.status == "Maintenance":
            raise BadRequestException(f"Target bed '{target_bed.name}' is under maintenance.")
        elif target_bed.status == "Cleaning":
            raise BadRequestException(f"Target bed '{target_bed.name}' is currently under cleaning.")
        elif target_bed.status in ("Inactive", "Blocked", "Unavailable", "Reserved") or target_bed.status != "Available":
            raise BadRequestException(f"Target bed '{target_bed.name}' is currently unavailable.")

        patient = await self.get_patient(source_bed.patient_id, current_user=current_user)
        from app.core.guards.provisional_patient_guard import verify_patient_not_provisional
        verify_patient_not_provisional(patient)

        allocation_time = source_bed.allocation_time
        admission_date = source_bed.admission_date
        source_room_name = source_bed.room.name if source_bed.room else ""
        target_room_name = target_bed.room.name if target_bed.room else ""

        target_bed.status = "Occupied"
        target_bed.patient_id = patient.id
        target_bed.patient = patient
        target_bed.allocation_time = allocation_time
        target_bed.admission_date = admission_date

        source_bed.status = "Available"
        source_bed.patient_id = None
        source_bed.patient = None
        source_bed.allocation_time = None
        source_bed.admission_date = None

        old_room_name = source_bed.room.name if source_bed.room else "None"
        old_floor_name = source_bed.room.floor.name if source_bed.room and source_bed.room.floor else "None"
        new_room_name = target_bed.room.name if target_bed.room else "None"
        new_floor_name = target_bed.room.floor.name if target_bed.room and target_bed.room.floor else "None"

        transfer_note = f"\n[Bed Transfer]: Transferred from Bed {source_bed.name} to Bed {target_bed.name} on {utc_now().strftime('%Y-%m-%d')}. From Room {old_room_name}, Floor {old_floor_name} to Room {new_room_name}, Floor {new_floor_name}"
        patient.medical_history = f"{patient.medical_history or ''}{transfer_note}".strip()

        await self.db.flush()

        log = BedActivityLog(
            type="transfer",
            message=(
                f"Patient {patient.first_name} {patient.last_name} transferred from Bed {source_bed.name} ({source_room_name}) "
                f"to Bed {target_bed.name} ({target_room_name})."
            ),
            floor_id=target_bed.room.floor_id if target_bed.room else None,
            room_id=target_bed.room_id,
            bed_id=target_bed.id,
            patient_id=patient.id,
            hospital_id=target_bed.hospital_id,
        )
        await self.repo.create_activity_log(log)

        try:
            from app.models.doctor_model import Doctor
            from app.models.appointment_model import Appointment
            from app.models.user_model import User
            from app.core.constants import AdmissionStatus
            from app.services.notification_service import NotificationService
            from sqlalchemy import select, desc

            notif_service = NotificationService(self.db)
            target_hospital_id = (
                target_bed.hospital_id
                or (source_bed.hospital_id if source_bed else None)
                or getattr(patient, "hospital_id", None)
            )

            # Fail-closed tenant isolation:
            # If hospital ownership cannot be established, skip all notifications
            # and do not execute any unscoped database queries.
            if target_hospital_id is not None:
                # 1. Notify Patient if user account exists and belongs to this hospital
                if patient.user_id:
                    pat_query = select(User.is_active).where(
                        User.id == patient.user_id,
                        User.hospital_id == target_hospital_id,
                    )
                    pat_user_active = await self.db.scalar(pat_query)
                    if pat_user_active:
                        await notif_service.dispatch_notification(
                            user_id=patient.user_id,
                            title="Bed Transfer",
                            message=f"You have been transferred from Bed {source_bed.name} ({source_room_name}) to Bed {target_bed.name} ({target_room_name}).",
                            notification_type="PATIENT_BED_TRANSFER",
                            reference_type="BED_ALLOCATION",
                            reference_id=target_bed.id,
                            priority="NORMAL",
                            email=patient.email,
                            phone=patient.phone,
                            hospital_id=target_hospital_id,
                        )

                # 2. Resolve Attending Doctor strictly within the same hospital tenant (FAIL-CLOSED)
                doc_user_id = None
                app_stmt = (
                    select(Appointment)
                    .where(
                        Appointment.patient_id == patient.id,
                        Appointment.hospital_id == target_hospital_id,
                        Appointment.admission_status == AdmissionStatus.ADMITTED,
                    )
                    .order_by(desc(Appointment.id))
                    .limit(1)
                )
                app_res = await self.db.execute(app_stmt)
                patient_app = app_res.scalar_one_or_none()

                if not patient_app or not patient_app.doctor_id:
                    app_stmt2 = (
                        select(Appointment)
                        .where(
                            Appointment.patient_id == patient.id,
                            Appointment.hospital_id == target_hospital_id,
                        )
                        .order_by(
                            desc(Appointment.appointment_date),
                            desc(Appointment.appointment_time),
                            desc(Appointment.id),
                        )
                        .limit(1)
                    )
                    app_res2 = await self.db.execute(app_stmt2)
                    patient_app = app_res2.scalar_one_or_none()

                if patient_app and patient_app.doctor_id:
                    doc_stmt = (
                        select(Doctor.user_id)
                        .join(User, Doctor.user_id == User.id)
                        .where(
                            Doctor.id == patient_app.doctor_id,
                            Doctor.is_deleted.is_(False),
                            User.is_active.is_(True),
                            Doctor.hospital_id == target_hospital_id,
                            User.hospital_id == target_hospital_id,
                        )
                    )
                    doc_user_id = await self.db.scalar(doc_stmt)

                if doc_user_id:
                    await notif_service.dispatch_notification(
                        user_id=doc_user_id,
                        title="Patient Bed Transfer",
                        message=f"Your patient {patient.first_name} {patient.last_name} has been transferred from Bed {source_bed.name} to Bed {target_bed.name} ({target_room_name}).",
                        notification_type="PATIENT_BED_TRANSFER",
                        reference_type="BED_ALLOCATION",
                        reference_id=target_bed.id,
                        priority="NORMAL",
                        email=None,
                        phone=None,
                        hospital_id=target_hospital_id,
                    )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch bed transfer notification: %s", exc)

        return await self.get_bed(target_bed.id, current_user=current_user)

    # Activity Log Services
    async def list_activity_logs(self, limit: int = 50, current_user: Any | None = None) -> List[BedActivityLog]:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        return await self.repo.list_activity_logs(limit, hospital_id=hospital_id)

    # Analytics Services
    async def get_analytics_summary(self, current_user: Any | None = None) -> BedAnalyticsSummaryResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        total_floors = await self.repo.count_floors(hospital_id=hospital_id)
        total_rooms = await self.repo.count_rooms(hospital_id=hospital_id)
        total_beds = await self.repo.count_beds(hospital_id=hospital_id)
        occupied_beds = await self.repo.count_occupied_beds(hospital_id=hospital_id)
        available_beds = await self.repo.count_available_beds(hospital_id=hospital_id)
        reserved_beds = await self.repo.count_reserved_beds(hospital_id=hospital_id)
        maint_clean_beds = await self.repo.count_maint_clean_beds(hospital_id=hospital_id)

        utilization_percentage = 0.0
        if total_beds > 0:
            utilization_percentage = round((occupied_beds / total_beds) * 100, 2)

        return BedAnalyticsSummaryResponse(
            total_floors=total_floors,
            total_rooms=total_rooms,
            total_beds=total_beds,
            occupied_beds=occupied_beds,
            available_beds=available_beds,
            reserved_beds=reserved_beds,
            maint_clean_beds=maint_clean_beds,
            utilization_percentage=utilization_percentage,
        )


    async def get_icu_analytics(self, current_user: Any | None = None) -> ICUAnalyticsResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        total, occupied, available = await self.repo.get_icu_bed_stats(hospital_id=hospital_id)

        utilization_percentage = 0.0
        if total > 0:
            utilization_percentage = round((occupied / total) * 100, 2)

        return ICUAnalyticsResponse(
            total_icu_beds=total,
            occupied_icu_beds=occupied,
            available_icu_beds=available,
            icu_utilization_percentage=utilization_percentage,
        )

    # Housekeeping & Cleaning Lifecycle Services
    async def get_cleaning_queue(self, current_user: Any | None = None) -> List[Bed]:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        query = (
            select(Bed)
            .where(Bed.status == BedStatus.CLEANING.value)
            .options(
                selectinload(Bed.room).selectinload(Room.floor)
            )
        )
        if hospital_id is not None:
            query = query.where(Bed.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def mark_cleaning_complete(self, bed_id: int, user_id: int, notes: str | None = None, current_user: Optional[Any] = None, hospital_id: int | None = None) -> Bed:
        bed = await self.get_bed(bed_id, current_user=current_user, hospital_id=hospital_id)
        if bed.status != BedStatus.CLEANING.value:
            raise BadRequestException(f"Bed is not in 'Cleaning' status (Current status: {bed.status})")

        bed.status = BedStatus.AVAILABLE.value
        bed.patient_id = None
        bed.patient = None
        bed.allocation_time = None
        bed.admission_date = None

        log = BedActivityLog(
            type="maintenance",
            message=f"Housekeeping sanitization completed for Bed {bed.name}. Status set to Available.{(' Notes: ' + notes) if notes else ''}",
            floor_id=bed.room.floor_id if bed.room else None,
            room_id=bed.room_id,
            bed_id=bed.id,
            hospital_id=bed.hospital_id,
        )
        await self.repo.create_activity_log(log)
        await self.db.flush()
        return bed

    # Export Bed Allocation Data
    async def export_bed_data(
        self,
        floor_id: Optional[int] = None,
        status: Optional[str] = None,
        room_id: Optional[int] = None,
        bed_type: Optional[str] = None,
        current_user: Any | None = None,
        x_hospital_id: Optional[int] = None,
    ) -> List[BedExportResponse]:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user, x_hospital_id=x_hospital_id)
        beds = await self.repo.list_beds(
            status=status,
            bed_type=bed_type,
            room_id=room_id,
            floor_id=floor_id,
            hospital_id=hospital_id,
        )

        export_items: List[BedExportResponse] = []
        for bed in beds:
            floor_label = "N/A"
            room_num = 0
            room_typ = "N/A"

            if bed.room:
                room_num = bed.room.number
                room_typ = bed.room.type or "N/A"
                if bed.room.floor:
                    if bed.room.floor.name and bed.room.floor.name != f"Floor {bed.room.floor.number}":
                        floor_label = f"Floor {bed.room.floor.number} - {bed.room.floor.name}"
                    else:
                        floor_label = f"Floor {bed.room.floor.number}"

            p_id = None
            p_code = None
            p_name = None
            disease = None
            adm_date = None

            if bed.patient and not getattr(bed.patient, "is_deleted", False) and bed.status == "Occupied":
                p_id = bed.patient.id
                p_code = getattr(bed.patient, "patient_code", None)
                p_name = f"{bed.patient.first_name} {bed.patient.last_name}".strip()
                disease = bed.patient.diagnosis or bed.patient.chronic_disease or None
                adm_date = bed.admission_date or bed.allocation_time

            export_items.append(
                BedExportResponse(
                    floor=floor_label,
                    room_number=room_num,
                    room_type=room_typ,
                    bed_id=bed.id,
                    bed_name=bed.name,
                    bed_type=bed.type or "General",
                    status=bed.status or "Available",
                    patient_id=p_id,
                    patient_code=p_code,
                    patient_name=p_name,
                    disease=disease,
                    admission_date=adm_date,
                )
            )
        return export_items

    async def export_bed_data_csv(
        self,
        floor_id: Optional[int] = None,
        status: Optional[str] = None,
        room_id: Optional[int] = None,
        bed_type: Optional[str] = None,
        current_user: Any | None = None,
        x_hospital_id: Optional[int] = None,
    ) -> str:
        import csv
        import io
        from app.utils.csv_security import sanitize_csv_cell

        items = await self.export_bed_data(
            floor_id=floor_id,
            status=status,
            room_id=room_id,
            bed_type=bed_type,
            current_user=current_user,
            x_hospital_id=x_hospital_id,
        )
        output = io.StringIO()
        writer = csv.writer(output)

        # Write Header
        writer.writerow([
            "Floor",
            "Room Number",
            "Room Type",
            "Bed ID",
            "Bed Name",
            "Bed Type",
            "Status",
            "Patient ID",
            "Patient Name",
            "Disease",
            "Admission Date",
        ])

        for item in items:
            adm_str = item.admission_date.strftime("%Y-%m-%d %H:%M:%S") if item.admission_date else ""
            writer.writerow([
                sanitize_csv_cell(item.floor),
                sanitize_csv_cell(item.room_number),
                sanitize_csv_cell(item.room_type),
                sanitize_csv_cell(item.bed_id),
                sanitize_csv_cell(item.bed_name or ""),
                sanitize_csv_cell(item.bed_type),
                sanitize_csv_cell(item.status),
                sanitize_csv_cell(item.patient_id or ""),
                sanitize_csv_cell(item.patient_name or ""),
                sanitize_csv_cell(item.disease or ""),
                sanitize_csv_cell(adm_str),
            ])

        return output.getvalue()

    async def export_bed_data_excel(
        self,
        floor_id: Optional[int] = None,
        status: Optional[str] = None,
        room_id: Optional[int] = None,
        bed_type: Optional[str] = None,
        current_user: Any | None = None,
        x_hospital_id: Optional[int] = None,
    ) -> io.BytesIO:
        import base64
        import io
        import os
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell
        from app.utils.excel_branding import auto_fit_columns
        from app.utils.helpers import utc_now
        from app.core.dependencies import resolve_tenant_id

        hosp_id = resolve_tenant_id(current_user, x_hospital_id=x_hospital_id)
        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hosp_id)

        items = await self.export_bed_data(
            floor_id=floor_id,
            status=status,
            room_id=room_id,
            bed_type=bed_type,
            current_user=current_user,
            x_hospital_id=x_hospital_id,
        )
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Bed Allocation Data"

        headers = [
            "Floor",
            "Room Number",
            "Room Type",
            "Bed ID",
            "Bed Name",
            "Bed Type",
            "Status",
            "Patient ID",
            "Patient Name",
            "Disease",
            "Admission Date",
        ]
        last_col_letter = get_column_letter(len(headers))

        # Resolve hospital logo (50 mm width at 96 DPI ≈ 189 px, preserving aspect ratio)
        logo_img = None
        try:
            from openpyxl.drawing.image import Image as XLImage

            logo_source = None
            raw_logo_path = getattr(branding, "logo_path", None)
            raw_data_uri = getattr(branding, "logo_data_uri", None)
            if raw_logo_path and os.path.exists(raw_logo_path):
                logo_source = raw_logo_path
            elif raw_data_uri and "," in raw_data_uri:
                b64_part = raw_data_uri.split(",", 1)[1].strip()
                logo_source = io.BytesIO(base64.b64decode(b64_part))

            if logo_source is not None:
                logo_img = XLImage(logo_source)
                target_w_px = round(50 * 96 / 25.4)  # 50 mm -> ~189 px
                orig_w = getattr(logo_img, "width", 0) or 0
                orig_h = getattr(logo_img, "height", 0) or 0
                if orig_w > 0 and orig_h > 0:
                    scale = target_w_px / orig_w
                    logo_img.width = target_w_px
                    logo_img.height = max(1, int(round(orig_h * scale)))
                else:
                    logo_img.width = target_w_px
                    logo_img.height = 60
                ws.add_image(logo_img, "A1")
        except Exception:
            logo_img = None

        # Set row dimensions for header area; expand if needed so logo never overlaps Row 5
        r1_h, r2_h, r3_h, r4_h = 26.0, 22.0, 20.0, 12.0
        if logo_img is not None:
            needed_pt = (logo_img.height * 72.0 / 96.0) + 6.0
            current_pt = r1_h + r2_h + r3_h
            if needed_pt > current_pt:
                r4_h = max(r4_h, round(needed_pt - current_pt + 6.0, 1))
        ws.row_dimensions[1].height = r1_h
        ws.row_dimensions[2].height = r2_h
        ws.row_dimensions[3].height = r3_h
        ws.row_dimensions[4].height = r4_h

        text_start_col = 2 if logo_img is not None else 1
        text_start_letter = get_column_letter(text_start_col)

        hospital_name = getattr(branding, "hospital_name", None) or "NexaCare Hospital"
        hospital_address = getattr(branding, "hospital_address", None)
        hospital_phone = getattr(branding, "hospital_phone", None)
        hospital_email = getattr(branding, "hospital_email", None)
        hospital_website = getattr(branding, "hospital_website", None)

        # Row 1: Hospital Name
        c1 = ws.cell(row=1, column=text_start_col, value=sanitize_excel_cell(hospital_name))
        c1.font = Font(size=14, bold=True, color="2563EB")
        c1.alignment = Alignment(horizontal="left", vertical="center")

        # Row 2: Hospital Address + Phone + Email + Website
        sub_info = []
        if hospital_address:
            sub_info.append(hospital_address)
        if hospital_phone:
            sub_info.append(f"Phone: {hospital_phone}")
        if hospital_email:
            sub_info.append(f"Email: {hospital_email}")
        if hospital_website:
            sub_info.append(f"Web: {hospital_website}")
        c2 = ws.cell(row=2, column=text_start_col, value=sanitize_excel_cell(" | ".join(sub_info) if sub_info else "Bed Allocation Management"))
        c2.font = Font(size=9, italic=True, color="475569")
        c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

        # Row 3: Export Title + Generated Date + Total Records
        gen_time = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
        c3 = ws.cell(
            row=3,
            column=text_start_col,
            value=sanitize_excel_cell(f"BED ALLOCATION REPORT  |  Generated At: {gen_time}  |  Total Records: {len(items)}"),
        )
        c3.font = Font(size=10, bold=True, color="1E293B")
        c3.alignment = Alignment(horizontal="left", vertical="center")

        # Merge header text across B-<last> (or A-<last> when no logo) so text sits immediately beside Column A logo
        ws.merge_cells(f"{text_start_letter}1:{last_col_letter}1")
        ws.merge_cells(f"{text_start_letter}2:{last_col_letter}2")
        ws.merge_cells(f"{text_start_letter}3:{last_col_letter}3")

        # Row 5: Table Headers (matching Billing Export styling)
        header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True, size=10)
        header_align = Alignment(horizontal="left", vertical="center", wrap_text=True)
        for col_idx, header in enumerate(headers, start=1):
            cell = ws.cell(row=5, column=col_idx, value=sanitize_excel_cell(header))
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_align
        ws.row_dimensions[5].height = 24

        for item in items:
            adm_str = format_datetime_ist_12h(item.admission_date, assume_utc_if_naive=True)
            ws.append([
                sanitize_excel_cell(item.floor),
                sanitize_excel_cell(item.room_number),
                sanitize_excel_cell(item.room_type),
                sanitize_excel_cell(item.bed_id),
                sanitize_excel_cell(item.bed_name or "-"),
                sanitize_excel_cell(item.bed_type),
                sanitize_excel_cell(item.status),
                sanitize_excel_cell(item.patient_id or "-"),
                sanitize_excel_cell(item.patient_name or "-"),
                sanitize_excel_cell(item.disease or "-"),
                sanitize_excel_cell(adm_str),
            ])

        ws.freeze_panes = "A6"
        ws.auto_filter.ref = f"A5:{last_col_letter}{ws.max_row}"

        auto_fit_columns(ws)
        if logo_img is not None:
            # Ensure Column A (~28 chars ≈ 201 px) accommodates the 50mm (~189 px) logo cleanly beside Column B
            ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 12, 28)

        try:
            ws.print_title_rows = "5:5"
            ws.sheet_view.showGridLines = True
            ws.oddFooter.center.text = f"{hospital_name} - Bed Allocation Report | Page &P of &N"
        except Exception:
            pass

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        return output


    async def export_bed_data_pdf(
        self,
        floor_id: Optional[int] = None,
        status: Optional[str] = None,
        room_id: Optional[int] = None,
        bed_type: Optional[str] = None,
        current_user: Any | None = None,
        x_hospital_id: Optional[int] = None,
    ) -> bytes:
        from jinja2 import Environment, FileSystemLoader
        from app.services.branding_resolver_service import BrandingResolverService
        from app.core.dependencies import resolve_tenant_id
        from app.utils.pdf_generator import html_to_pdf
        from app.utils.helpers import utc_now

        hosp_id = resolve_tenant_id(current_user, x_hospital_id=x_hospital_id)
        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hosp_id)

        items = await self.export_bed_data(
            floor_id=floor_id,
            status=status,
            room_id=room_id,
            bed_type=bed_type,
            current_user=current_user,
            x_hospital_id=x_hospital_id,
        )

        formatted_items = []
        for item in items:
            adm_str = format_datetime_ist_12h(item.admission_date, assume_utc_if_naive=True)
            formatted_items.append({
                "floor": item.floor or "-",
                "room_number": item.room_number if item.room_number else "-",
                "room_type": item.room_type or "-",
                "bed_id": item.bed_id,
                "bed_name": item.bed_name or "-",
                "bed_type": item.bed_type or "-",
                "status": item.status or "-",
                "patient_id": item.patient_id if item.patient_id is not None else "-",
                "patient_code": item.patient_code or "-",
                "patient_name": item.patient_name or "-",
                "disease": item.disease or "-",
                "admission_date": adm_str,
            })

        env = Environment(loader=FileSystemLoader("app/templates"))
        template = env.get_template("bed_allocation_export_template.html")

        html_content = template.render(
            items=formatted_items,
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
            report_title="BED ALLOCATION REPORT",
            total_records=len(items),
        )

        return html_to_pdf(html_content)
