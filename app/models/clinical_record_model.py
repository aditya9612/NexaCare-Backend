from datetime import datetime
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import TimestampMixin, SoftDeleteMixin


class ClinicalRecord(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "clinical_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    hospital_id: Mapped[int | None] = mapped_column(
        ForeignKey("hospitals.id", ondelete="CASCADE"), nullable=True, index=True
    )
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), nullable=False, index=True)
    doctor_id: Mapped[int] = mapped_column(ForeignKey("doctors.id", ondelete="CASCADE"), nullable=False, index=True)
    appointment_id: Mapped[int | None] = mapped_column(ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True, index=True)
    
    symptoms: Mapped[str | None] = mapped_column(Text, nullable=True)
    diagnosis: Mapped[str | None] = mapped_column(Text, nullable=True)
    treatment_plan: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Offline-first sync draft tracking & legal attestation (Phase 3 additive)
    is_draft: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", index=True)
    is_finalized: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", index=True)
    signed_by_doctor_id: Mapped[int | None] = mapped_column(ForeignKey("doctors.id"), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_op_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)

    hospital = relationship("Hospital")
    patient = relationship("Patient", back_populates="clinical_records")
    doctor = relationship("Doctor", foreign_keys=[doctor_id], back_populates="clinical_records")
    signed_by_doctor = relationship("Doctor", foreign_keys=[signed_by_doctor_id])
    appointment = relationship("Appointment", back_populates="clinical_record")
