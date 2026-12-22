from sqlalchemy import ForeignKey, Integer, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.hospital_model import Hospital
from app.models.mixins import TimestampMixin


class NurseSetting(Base, TimestampMixin):
    __tablename__ = "nurse_settings"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        nullable=False,
    )

    emergency_alert_acknowledgement_timeout_minutes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    nurse_task_completion_timeout_minutes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    attendance_check_in_grace_minutes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    attendance_check_out_grace_minutes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )

    hospital: Mapped["Hospital"] = relationship()
