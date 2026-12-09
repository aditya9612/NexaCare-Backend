from fastapi import APIRouter, Depends, Request, Response

from app.core.dependencies import CurrentUser, DbSession, require_module, resolve_tenant_id
from app.core.exceptions import BadRequestException
from app.repositories.doctor_repository import DoctorRepository
from app.services.letterhead_service import LetterheadService

router = APIRouter(dependencies=[Depends(require_module("PHARMACY"))])


@router.get(
    "/{prescription_id}/download",
    summary="Download Hospital Letterhead",
    response_class=Response,
    responses={
        200: {
            "description": "Hospital Letterhead PDF document",
            "content": {
                "application/pdf": {
                    "schema": {
                        "type": "string",
                        "format": "binary",
                    }
                }
            },
        }
    },
)
async def download_hospital_letterhead(
    prescription_id: int,
    db: DbSession,
    current_user: CurrentUser,
    request: Request,
):
    raw_xh = request.headers.get("X-Hospital-Id")
    x_hospital_id: int | None = None
    if raw_xh is not None and raw_xh.strip() != "":
        try:
            x_hospital_id = int(raw_xh)
        except ValueError:
            raise BadRequestException("Invalid hospital ID provided in X-Hospital-Id header")

    hospital_id = resolve_tenant_id(current_user, x_hospital_id)
    doctor = await DoctorRepository(db).get_by_user_id(current_user.id)
    return await LetterheadService(db).generate_letterhead_pdf(
        prescription_id=prescription_id,
        hospital_id=hospital_id,
        doctor_id=doctor.id if doctor else None,
        current_user=current_user,
    )
