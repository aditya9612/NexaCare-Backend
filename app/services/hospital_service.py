from pathlib import Path
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from app.core.exceptions import BadRequestException, NotFoundException, ConflictException
from app.models.hospital_model import Hospital
from app.models.user_model import User
from app.core.constants import UserRole
from app.repositories.hospital_repository import HospitalRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.rbac_repository import RBACRepository
from app.repositories.auth_repository import AuthRepository
from app.schemas.hospital_schema import (
    HospitalCreate,
    HospitalUpdate,
    HospitalResponse,
    HospitalStatsResponse,
)
from app.schemas.user_schema import UserCreate, UserUpdate, UserResponse
from app.core.security import get_password_hash
from app.utils.helpers import generate_user_code

def _safe_unlink_upload_file(path: str | None) -> None:
    """Safely remove an uploaded file only if it resides inside settings.UPLOAD_DIR."""
    if not path:
        return
    try:
        from app.core.config import settings
        from app.core.logger import logger

        upload_root = Path(settings.UPLOAD_DIR).resolve()
        target = Path(path).resolve()
        if not target.is_relative_to(upload_root):
            logger.warning("Refusing to delete file outside UPLOAD_DIR: %s", path)
            return
        if target.is_file():
            target.unlink()
    except OSError as exc:
        from app.core.logger import logger
        logger.warning("Failed to remove hospital logo file %s: %s", path, exc)


def _get_sync_session(db: object) -> Session | None:
    sync_session = getattr(db, "sync_session", None)
    return sync_session if isinstance(sync_session, Session) else None


def _register_session_file_cleanup_hooks(sync_session: Session) -> None:
    """Register idempotent after_commit and after_rollback hooks once per Session."""
    if sync_session.info.get("_hospital_file_cleanup_hooks_registered"):
        return

    def _on_after_commit(session: Session) -> None:
        to_delete = list(session.info.pop("_pending_post_commit_unlinks", []))
        session.info.pop("_pending_post_rollback_unlinks", None)
        for file_path in to_delete:
            _safe_unlink_upload_file(file_path)

    def _on_after_rollback(session: Session) -> None:
        to_delete = list(session.info.pop("_pending_post_rollback_unlinks", []))
        session.info.pop("_pending_post_commit_unlinks", None)
        for file_path in to_delete:
            _safe_unlink_upload_file(file_path)

    event.listen(sync_session, "after_commit", _on_after_commit)
    event.listen(sync_session, "after_rollback", _on_after_rollback)
    sync_session.info["_hospital_file_cleanup_hooks_registered"] = True


def _schedule_post_commit_unlink(db: object, path: str | None) -> None:
    if not path:
        return
    sync_session = _get_sync_session(db)
    if sync_session is None:
        return
    _register_session_file_cleanup_hooks(sync_session)
    pending = sync_session.info.setdefault("_pending_post_commit_unlinks", [])
    if path not in pending:
        pending.append(path)


def _schedule_post_rollback_unlink(db: object, path: str | None) -> None:
    if not path:
        return
    sync_session = _get_sync_session(db)
    if sync_session is None:
        return
    _register_session_file_cleanup_hooks(sync_session)
    pending = sync_session.info.setdefault("_pending_post_rollback_unlinks", [])
    if path not in pending:
        pending.append(path)


def _unschedule_post_rollback_unlink(db: object, path: str | None) -> None:
    if not path:
        return
    sync_session = _get_sync_session(db)
    if sync_session is None:
        return
    pending = sync_session.info.get("_pending_post_rollback_unlinks")
    if isinstance(pending, list) and path in pending:
        pending.remove(path)


class HospitalService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = HospitalRepository(db)
        self.rbac_repo = RBACRepository(db)
        self.audit_repo = AuditRepository(db)

    async def create_hospital(self, data: HospitalCreate, user_id: int) -> HospitalResponse:
        existing = await self.repo.get_by_email(data.email)
        if existing:
            raise ConflictException("Hospital with this email already exists")
        hospital = Hospital(**data.model_dump())
        hospital = await self.repo.create(hospital)
        await self.audit_repo.create("create", "hospitals", user_id=user_id, resource_id=str(hospital.id))
        return HospitalResponse.model_validate(hospital)

    async def list_hospitals(self) -> list[HospitalResponse]:
        hospitals = await self.repo.list_hospitals()
        return [HospitalResponse.model_validate(h) for h in hospitals]

    async def get_hospital(self, id: int) -> HospitalResponse:
        hospital = await self.repo.get_by_id(id)
        if not hospital:
            raise NotFoundException("Hospital not found")
        return HospitalResponse.model_validate(hospital)

    async def update_hospital(self, id: int, data: HospitalUpdate, user_id: int) -> HospitalResponse:
        hospital = await self.repo.get_by_id(id)
        if not hospital:
            raise NotFoundException("Hospital not found")
        
        if data.email:
            existing = await self.repo.get_by_email(data.email)
            if existing and existing.id != id:
                raise ConflictException("Hospital with this email already exists")

        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(hospital, key, value)
        hospital = await self.repo.update(hospital)
        await self.audit_repo.create("update", "hospitals", user_id=user_id, resource_id=str(hospital.id))
        from app.services.branding_resolver_service import clear_branding_cache
        clear_branding_cache(hospital.id)
        return HospitalResponse.model_validate(hospital)

    async def _save_hospital_image_field(
        self,
        id: int,
        file,
        user_id: int,
        field_name: str,
        audit_action: str,
        extra_fields: dict[str, object] | None = None,
        audit_details: str | None = None,
        defer_old_file_cleanup: bool = False,
    ) -> HospitalResponse:
        """Validate, store, and persist an image upload on a Hospital path column."""
        import os
        hospital = await self.repo.get_by_id(id)
        if not hospital:
            raise NotFoundException("Hospital not found")

        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise BadRequestException("File format not supported. Only PNG, JPG, JPEG, and WEBP images are allowed.")

        from app.utils.file_upload import save_upload_file
        from app.core.config import settings

        old_path = getattr(hospital, field_name, None)
        old_extra_values = {key: getattr(hospital, key, None) for key in (extra_fields or {})}
        dest_dir = os.path.join(settings.UPLOAD_DIR, "hospitals")

        file_path = await save_upload_file(file, dest_dir, subfolder="hospitals")
        if defer_old_file_cleanup:
            _schedule_post_rollback_unlink(self.db, file_path)
        setattr(hospital, field_name, file_path)
        for key, value in (extra_fields or {}).items():
            setattr(hospital, key, value)

        try:
            hospital = await self.repo.update(hospital)
        except Exception:
            setattr(hospital, field_name, old_path)
            for key, old_value in old_extra_values.items():
                setattr(hospital, key, old_value)
            if defer_old_file_cleanup:
                _unschedule_post_rollback_unlink(self.db, file_path)
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
            raise

        if old_path and old_path != file_path:
            if defer_old_file_cleanup:
                _schedule_post_commit_unlink(self.db, old_path)
            elif os.path.exists(old_path):
                try:
                    os.remove(old_path)
                except Exception:
                    pass

        await self.audit_repo.create(
            audit_action,
            "hospitals",
            user_id=user_id,
            resource_id=str(hospital.id),
            details=audit_details,
        )
        from app.services.branding_resolver_service import clear_branding_cache
        clear_branding_cache(hospital.id)
        return HospitalResponse.model_validate(hospital)

    async def upload_logo(self, id: int, file, user_id: int) -> HospitalResponse:
        return await self._save_hospital_image_field(id, file, user_id, "logo_path", "upload_logo")

    async def replace_logo(self, id: int, file, user_id: int) -> HospitalResponse:
        """Replace an existing hospital logo with transaction-safe post-commit cleanup."""
        return await self._save_hospital_image_field(
            id,
            file,
            user_id,
            "logo_path",
            "update_logo",
            defer_old_file_cleanup=True,
        )

    async def _delete_hospital_image_field(
        self, id: int, user_id: int, field_name: str, audit_action: str
    ) -> HospitalResponse:
        """Clear a hospital image path column in DB and unlink old file only after commit."""
        hospital = await self.repo.get_by_id(id)
        if not hospital:
            raise NotFoundException("Hospital not found")

        old_path = getattr(hospital, field_name, None)
        if old_path:
            setattr(hospital, field_name, None)
            hospital = await self.repo.update(hospital)
            _schedule_post_commit_unlink(self.db, old_path)

        await self.audit_repo.create(audit_action, "hospitals", user_id=user_id, resource_id=str(hospital.id))
        from app.services.branding_resolver_service import clear_branding_cache
        clear_branding_cache(hospital.id)
        return HospitalResponse.model_validate(hospital)

    async def delete_logo(self, id: int, user_id: int) -> HospitalResponse:
        """Clear hospital logo_path in DB and remove the old file only after commit."""
        return await self._delete_hospital_image_field(id, user_id, "logo_path", "delete_logo")

    async def upload_accreditation_logo(
        self,
        id: int,
        file,
        user_id: int,
        is_nabh_accredited: bool | None = None,
    ) -> HospitalResponse:
        """Upload NABH/accreditation badge image and optionally update accreditation status."""
        extra_fields = (
            {"is_nabh_accredited": bool(is_nabh_accredited)}
            if is_nabh_accredited is not None
            else None
        )
        audit_details = (
            f"is_nabh_accredited={bool(is_nabh_accredited)}"
            if is_nabh_accredited is not None
            else None
        )
        return await self._save_hospital_image_field(
            id,
            file,
            user_id,
            "accreditation_logo_path",
            "upload_accreditation_logo",
            extra_fields=extra_fields,
            audit_details=audit_details,
        )

    async def replace_accreditation_logo(
        self,
        id: int,
        file,
        user_id: int,
        is_nabh_accredited: bool | None = None,
    ) -> HospitalResponse:
        """Replace NABH/accreditation badge image with transaction-safe post-commit cleanup."""
        extra_fields = (
            {"is_nabh_accredited": bool(is_nabh_accredited)}
            if is_nabh_accredited is not None
            else None
        )
        audit_details = (
            f"is_nabh_accredited={bool(is_nabh_accredited)}"
            if is_nabh_accredited is not None
            else None
        )
        return await self._save_hospital_image_field(
            id,
            file,
            user_id,
            "accreditation_logo_path",
            "update_accreditation_logo",
            extra_fields=extra_fields,
            audit_details=audit_details,
            defer_old_file_cleanup=True,
        )

    async def delete_accreditation_logo(self, id: int, user_id: int) -> HospitalResponse:
        """Clear hospital accreditation_logo_path in DB and remove old file only after commit."""
        return await self._delete_hospital_image_field(
            id, user_id, "accreditation_logo_path", "delete_accreditation_logo"
        )

    async def delete_hospital(self, id: int, user_id: int) -> None:
        hospital = await self.repo.get_by_id(id)
        if not hospital:
            raise NotFoundException("Hospital not found")
        await self.repo.delete(hospital)
        await self.audit_repo.create("delete", "hospitals", user_id=user_id, resource_id=str(id))

    async def get_hospital_stats(self, id: int) -> HospitalStatsResponse:
        hospital = await self.repo.get_by_id(id)
        if not hospital:
            raise NotFoundException("Hospital not found")
        stats = await self.repo.get_stats(id)
        return HospitalStatsResponse.model_validate(stats)

    # Hospital Admin Management
    async def create_hospital_admin(self, data: UserCreate, user_id: int) -> UserResponse:
        # Resolve role
        role = await self.rbac_repo.get_role_by_name(UserRole.HOSPITAL_ADMIN)
        if not role:
            raise BadRequestException("Hospital Admin role not seeded")

        # Validate hospital
        if not data.hospital_id:
            raise BadRequestException("hospital_id is required for hospital admin")
        hospital = await self.repo.get_by_id(data.hospital_id)
        if not hospital:
            raise NotFoundException("Hospital not found")

        # Check duplicate email
        auth_repo = AuthRepository(self.db)
        existing_user = await auth_repo.get_by_email(data.email)
        if existing_user:
            raise ConflictException("User with this email already exists")

        # Check duplicate phone
        if data.phone:
            existing_phone = await auth_repo.get_by_phone(data.phone)
            if existing_phone:
                raise ConflictException("User with this phone number already exists")

        # Create user
        user = User(
            user_code=generate_user_code(),
            email=data.email.strip().lower(),
            hashed_password=get_password_hash(data.password),
            full_name=data.full_name,
            phone=data.phone,
            role_id=role.id,
            hospital_id=data.hospital_id,
            gender=data.gender,
            date_of_birth=data.date_of_birth,
            is_active=True,
            is_verified=True,
        )
        user = await self.repo.create_admin_user(user)
        await self.audit_repo.create("create", "users", user_id=user_id, resource_id=str(user.id))
        return UserResponse(
            id=user.id,
            user_code=user.user_code,
            email=user.email,
            full_name=user.full_name,
            phone=user.phone,
            role_id=user.role_id,
            role_name=UserRole.HOSPITAL_ADMIN,
            hospital_id=user.hospital_id,
            profile_image=user.profile_image,
            gender=user.gender,
            date_of_birth=user.date_of_birth,
            is_active=user.is_active,
            is_verified=user.is_verified,
            last_login=user.last_login,
            created_at=user.created_at,
            updated_at=user.updated_at
        )

    async def list_hospital_admins(self) -> list[UserResponse]:
        admins = await self.repo.list_admins()
        return [
            UserResponse(
                id=u.id,
                user_code=u.user_code,
                email=u.email,
                full_name=u.full_name,
                phone=u.phone,
                role_id=u.role_id,
                role_name=UserRole.HOSPITAL_ADMIN,
                hospital_id=u.hospital_id,
                profile_image=u.profile_image,
                gender=u.gender,
                date_of_birth=u.date_of_birth,
                is_active=u.is_active,
                is_verified=u.is_verified,
                last_login=u.last_login,
                created_at=u.created_at,
                updated_at=u.updated_at
            )
            for u in admins
        ]

    async def update_hospital_admin(self, admin_id: int, data: UserUpdate, user_id: int) -> UserResponse:
        admin = await self.repo.get_admin_by_id(admin_id)
        if not admin:
            raise NotFoundException("Hospital Admin user not found")
        
        auth_repo = AuthRepository(self.db)

        # Check duplicate email
        if data.email:
            email_norm = str(data.email).strip().lower()
            existing_email = await auth_repo.get_by_email(email_norm)
            if existing_email and existing_email.id != admin_id:
                raise ConflictException("User with this email already exists")

        # Check duplicate phone
        if data.phone:
            existing_phone = await auth_repo.get_by_phone(data.phone)
            if existing_phone and existing_phone.id != admin_id:
                raise ConflictException("User with this phone number already exists")

        for key, value in data.model_dump(exclude_unset=True).items():
            if key == "email" and value:
                value = str(value).strip().lower()
            setattr(admin, key, value)
        await self.db.flush()
        await self.db.refresh(admin)
        await self.audit_repo.create("update", "users", user_id=user_id, resource_id=str(admin.id))
        return UserResponse(
            id=admin.id,
            user_code=admin.user_code,
            email=admin.email,
            full_name=admin.full_name,
            phone=admin.phone,
            role_id=admin.role_id,
            role_name=UserRole.HOSPITAL_ADMIN,
            hospital_id=admin.hospital_id,
            profile_image=admin.profile_image,
            gender=admin.gender,
            date_of_birth=admin.date_of_birth,
            is_active=admin.is_active,
            is_verified=admin.is_verified,
            last_login=admin.last_login,
            created_at=admin.created_at,
            updated_at=admin.updated_at
        )

    async def delete_hospital_admin(self, admin_id: int, user_id: int) -> None:
        admin = await self.repo.get_admin_by_id(admin_id)
        if not admin:
            raise NotFoundException("Hospital Admin user not found")
        admin.is_active = False
        await self.db.flush()
        await self.audit_repo.create("deactivate", "users", user_id=user_id, resource_id=str(admin_id))
