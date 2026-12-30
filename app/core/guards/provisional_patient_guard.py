"""Provisional Patient Safety Guard.
Enforces multi-tier lockouts preventing provisional or quarantined patients
from entering financial billing, invoice generation, discharge clearances,
or insurance claims before online supervisory identity verification.
"""
from typing import Optional
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException
from app.models.patient_model import Patient


def verify_patient_not_provisional(patient: Optional[Patient]) -> None:
    """Synchronous in-memory guard checking an already loaded Patient instance."""
    if not patient:
        return
    is_prov = getattr(patient, "is_provisional", False) is True
    reg_status = getattr(patient, "registration_status", None)
    if is_prov or (isinstance(reg_status, str) and reg_status in ("PROVISIONAL", "QUARANTINED")):
        raise BadRequestException(
            "Financial, lab, pharmacy, bed allocation, and discharge operations are strictly locked for provisional offline patients. "
            "Formal identity verification at the front desk is required prior to online-only clinical or financial workflows."
        )


async def check_patient_not_provisional_by_id(
    patient_id: int, hospital_id: Optional[int], db: AsyncSession
) -> None:
    """Database query guard checking patient status by patient_id and hospital_id.

    Fails closed when hospital_id is missing to prevent accidental cross-tenant lookups.
    """
    if hospital_id is None or hospital_id <= 0:
        raise BadRequestException(
            "Valid hospital tenant context is required for provisional patient verification."
        )
    stmt = select(Patient).where(Patient.id == patient_id, Patient.hospital_id == hospital_id)
    res = await db.execute(stmt)
    patient = res.scalar_one_or_none()
    if patient:
        verify_patient_not_provisional(patient)

