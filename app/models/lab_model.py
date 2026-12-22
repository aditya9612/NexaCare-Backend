from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import SoftDeleteMixin, TimestampMixin


class LabTest(Base, TimestampMixin, SoftDeleteMixin):
    """Catalog of available lab tests."""

    __tablename__ = "lab_tests"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    hospital_id: Mapped[int | None] = mapped_column(
        ForeignKey("hospitals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    test_code: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    test_name: Mapped[str] = mapped_column(String(255), index=True)
    category: Mapped[str] = mapped_column(String(100), index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[float] = mapped_column(Float, default=0.0)
    sample_type: Mapped[str] = mapped_column(String(100), default="blood")
    turnaround_hours: Mapped[int] = mapped_column(Integer, default=24)
    normal_range: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.department_id"), nullable=True, index=True)
    doctor_id: Mapped[int | None] = mapped_column(ForeignKey("doctors.id"), nullable=True, index=True)

    orders: Mapped[list["TestOrder"]] = relationship(back_populates="lab_test")
    department = relationship("Department", back_populates="lab_tests")

    @property
    def catalog_status(self) -> str:
        return "Active" if self.is_active else "Inactive"

    @catalog_status.setter
    def catalog_status(self, value: str | None) -> None:
        if value is not None:
            clean = str(value).strip().lower()
            self.is_active = clean in ("active", "true", "1")


class TestOrder(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "test_orders"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    hospital_id: Mapped[int | None] = mapped_column(
        ForeignKey("hospitals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    order_number: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    doctor_id: Mapped[int | None] = mapped_column(ForeignKey("doctors.id"), nullable=True)
    lab_test_id: Mapped[int] = mapped_column(ForeignKey("lab_tests.id"), index=True)
    appointment_id: Mapped[int | None] = mapped_column(ForeignKey("appointments.id"), nullable=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.department_id"), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(50), default="ordered", index=True)
    priority: Mapped[str] = mapped_column(String(20), default="normal")
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    ordered_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    billing_id: Mapped[int | None] = mapped_column(ForeignKey("billings.id", ondelete="SET NULL"), nullable=True, index=True)

    lab_test: Mapped["LabTest"] = relationship(back_populates="orders")
    patient = relationship("Patient")
    doctor = relationship("Doctor")
    created_by_user = relationship("User", foreign_keys=[created_by])
    samples: Mapped[list["Sample"]] = relationship(back_populates="test_order", cascade="all, delete-orphan")
    results: Mapped[list["TestResult"]] = relationship(back_populates="test_order", cascade="all, delete-orphan")
    reports: Mapped[list["LabReport"]] = relationship(back_populates="test_order", cascade="all, delete-orphan")
    ocr_extractions: Mapped[list["LabOcrExtraction"]] = relationship(back_populates="test_order", cascade="all, delete-orphan")
    department = relationship("Department", back_populates="test_orders")


class Sample(Base, TimestampMixin):
    __tablename__ = "samples"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    test_order_id: Mapped[int] = mapped_column(ForeignKey("test_orders.id"), index=True)
    sample_code: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    sample_type: Mapped[str] = mapped_column(String(100))
    collected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    collection_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    collected_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="pending", index=True)
    volume: Mapped[str | None] = mapped_column(String(100), nullable=True)
    vial_condition: Mapped[str | None] = mapped_column(String(100), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    test_order: Mapped["TestOrder"] = relationship(back_populates="samples")
    collected_by_user = relationship("User", foreign_keys=[collected_by])


class TestResult(Base, TimestampMixin):
    __tablename__ = "test_results"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    test_order_id: Mapped[int] = mapped_column(ForeignKey("test_orders.id"), index=True)
    parameter_name: Mapped[str] = mapped_column(String(255))
    result_value: Mapped[str] = mapped_column(String(255))
    unit: Mapped[str | None] = mapped_column(String(50), nullable=True)
    normal_range: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_critical: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(50), default="pending", index=True)
    entered_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    entered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    document_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    remark: Mapped[str] = mapped_column(String(500), nullable=False)

    test_order: Mapped["TestOrder"] = relationship(back_populates="results")


class LabReport(Base, TimestampMixin):
    __tablename__ = "lab_reports"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    test_order_id: Mapped[int] = mapped_column(ForeignKey("test_orders.id"), index=True)
    report_number: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(50), default="draft", index=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    report_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    technician_verified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    technician_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    technician_remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    doctor_verified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    doctor_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    doctor_remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    generated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    test_order: Mapped["TestOrder"] = relationship(back_populates="reports")
    ocr_extraction: Mapped[list["LabOcrExtraction"]] = relationship(back_populates="report")
    share_logs: Mapped[list["LabReportShareLog"]] = relationship(
        back_populates="report", cascade="all, delete-orphan"
    )



class LabOcrExtraction(Base, TimestampMixin):
    __tablename__ = "lab_ocr_extractions"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    test_order_id: Mapped[int] = mapped_column(ForeignKey("test_orders.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[int | None] = mapped_column(ForeignKey("patients.id", ondelete="SET NULL"), nullable=True, index=True)
    report_id: Mapped[int | None] = mapped_column(ForeignKey("lab_reports.id", ondelete="SET NULL"), nullable=True, index=True)

    # Extracted Patient Identifiers
    extracted_patient_code: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    extracted_first_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    extracted_last_name: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # File data
    file_path: Mapped[str] = mapped_column(String(500))

    # Processing metadata
    status: Mapped[str] = mapped_column(String(50), default="pending_review", index=True)  # pending_review, approved, rejected
    model_used: Mapped[str | None] = mapped_column(String(100), nullable=True)
    extracted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    # Relationships
    test_order: Mapped["TestOrder"] = relationship(back_populates="ocr_extractions")
    report: Mapped["LabReport"] = relationship(back_populates="ocr_extraction")
    patient = relationship("Patient")
    items: Mapped[list["LabOcrExtractionItem"]] = relationship(back_populates="extraction", cascade="all, delete-orphan")


class LabOcrExtractionItem(Base, TimestampMixin):
    __tablename__ = "lab_ocr_extraction_items"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    ocr_extraction_id: Mapped[int] = mapped_column(ForeignKey("lab_ocr_extractions.id", ondelete="CASCADE"), index=True)
    parameter_name: Mapped[str] = mapped_column(String(255), index=True)
    result_value: Mapped[str | None] = mapped_column(String(255), nullable=True)
    normal_range: Mapped[str | None] = mapped_column(String(255), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(50), nullable=True)
    remarks: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_matched_catalog: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(50), default="pending", index=True)  # pending, completed

    extraction: Mapped["LabOcrExtraction"] = relationship(back_populates="items")


class LabReportShareLog(Base, TimestampMixin):
    __tablename__ = "lab_report_share_logs"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    hospital_id: Mapped[int | None] = mapped_column(
        ForeignKey("hospitals.id", ondelete="SET NULL"), nullable=True, index=True
    )
    report_id: Mapped[int] = mapped_column(
        ForeignKey("lab_reports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id: Mapped[int] = mapped_column(
        ForeignKey("patients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sharing_method: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    recipient_details: Mapped[str] = mapped_column(String(255), nullable=False)
    shared_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    shared_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    delivery_status: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    report: Mapped["LabReport"] = relationship(back_populates="share_logs")
    patient = relationship("Patient")
    shared_by_user = relationship("User", foreign_keys=[shared_by])


