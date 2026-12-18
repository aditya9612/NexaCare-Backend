from sqlalchemy import ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.constants import AppointmentOcrStatus
from app.core.database import Base
from app.models.mixins import TimestampMixin


class AppointmentOcrExtraction(Base, TimestampMixin):
    """Stores a dual-document Appointment OCR extraction session."""

    __tablename__ = "appointment_ocr_extractions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int | None] = mapped_column(
        ForeignKey("patients.id", ondelete="SET NULL"), nullable=True, index=True
    )
    doctor_id: Mapped[int | None] = mapped_column(
        ForeignKey("doctors.id", ondelete="SET NULL"), nullable=True, index=True
    )
    department_id: Mapped[int | None] = mapped_column(
        ForeignKey("departments.department_id", ondelete="SET NULL"), nullable=True, index=True
    )
    appointment_id: Mapped[int | None] = mapped_column(
        ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    combined_draft: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    conflicts: Mapped[list | None] = mapped_column(JSON, nullable=True)
    missing_required_fields: Mapped[list | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), default=AppointmentOcrStatus.PENDING.value, nullable=False, index=True
    )
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    documents: Mapped[list["AppointmentOcrDocument"]] = relationship(
        back_populates="extraction", cascade="all, delete-orphan"
    )
    patient = relationship("Patient")
    doctor = relationship("Doctor")
    department = relationship("Department")
    appointment = relationship("Appointment")


class AppointmentOcrDocument(Base, TimestampMixin):
    """Stores a prescription or referral document belonging to an Appointment OCR extraction."""

    __tablename__ = "appointment_ocr_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    extraction_id: Mapped[int] = mapped_column(
        ForeignKey("appointment_ocr_extractions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    extracted_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    extracted_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    extraction_status: Mapped[str] = mapped_column(
        String(32), default=AppointmentOcrStatus.PENDING.value, nullable=False, index=True
    )

    extraction: Mapped["AppointmentOcrExtraction"] = relationship(back_populates="documents")
