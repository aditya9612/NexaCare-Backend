from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.constants import ReferrerType
from app.core.database import Base
from app.models.mixins import SoftDeleteMixin, TimestampMixin


class Referrer(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "patient_referrers"
    __table_args__ = (
        UniqueConstraint("hospital_id", "phone_key", name="uq_patient_referrers_hospital_phone_key"),
        UniqueConstraint("hospital_id", "internal_doctor_id", name="uq_patient_referrers_hospital_doctor"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), index=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    phone_key: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    type: Mapped[str] = mapped_column(String(20), default=ReferrerType.OTHER, index=True)
    internal_doctor_id: Mapped[int | None] = mapped_column(
        ForeignKey("doctors.id", ondelete="SET NULL"), nullable=True, index=True
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    hospital = relationship("Hospital", foreign_keys=[hospital_id], lazy="selectin")
    internal_doctor = relationship("Doctor", foreign_keys=[internal_doctor_id], lazy="selectin")
    patients = relationship("Patient", back_populates="referrer", foreign_keys="Patient.referred_by_id")
