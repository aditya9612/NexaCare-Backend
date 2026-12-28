from sqlalchemy.ext.asyncio import AsyncSession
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
    HospitalListWithCountsResponse,
    HospitalUpdate,
    HospitalResponse,
    HospitalStatsResponse,
)
from app.schemas.user_schema import (
    HospitalAdminListWithCountsResponse,
    UserCreate,
    UserUpdate,
    UserResponse,
)
from app.core.security import get_password_hash
from app.utils.helpers import generate_user_code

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

    async def list_hospitals_with_counts(
        self,
        page: int = 1,
        size: int = 100,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> HospitalListWithCountsResponse:
        import math

        skip = (page - 1) * size
        hospitals = await self.repo.list_hospitals(
            skip=skip, limit=size, search=search, is_active=is_active
        )
        matched_total = await self.repo.count_hospitals(search=search, is_active=is_active)
        counts = await self.repo.get_hospital_counts()
        pages = math.ceil(matched_total / size) if matched_total > 0 else 0
        return HospitalListWithCountsResponse(
            items=[HospitalResponse.model_validate(h) for h in hospitals],
            total=matched_total,
            page=page,
            size=size,
            pages=pages,
            total_hospitals=counts["total_hospitals"],
            active_hospitals=counts["active_hospitals"],
            inactive_hospitals=counts["inactive_hospitals"],
        )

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
        self, id: int, file, user_id: int, field_name: str, audit_action: str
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
        dest_dir = os.path.join(settings.UPLOAD_DIR, "hospitals")

        file_path = await save_upload_file(file, dest_dir, subfolder="hospitals")
        setattr(hospital, field_name, file_path)

        try:
            hospital = await self.repo.update(hospital)
        except Exception:
            setattr(hospital, field_name, old_path)
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
            raise

        if old_path and old_path != file_path and os.path.exists(old_path):
            try:
                os.remove(old_path)
            except Exception:
                pass

        await self.audit_repo.create(audit_action, "hospitals", user_id=user_id, resource_id=str(hospital.id))
        from app.services.branding_resolver_service import clear_branding_cache
        clear_branding_cache(hospital.id)
        return HospitalResponse.model_validate(hospital)

    async def upload_logo(self, id: int, file, user_id: int) -> HospitalResponse:
        return await self._save_hospital_image_field(id, file, user_id, "logo_path", "upload_logo")

    async def upload_accreditation_logo(self, id: int, file, user_id: int) -> HospitalResponse:
        """Upload NABH/accreditation badge image for a hospital tenant."""
        return await self._save_hospital_image_field(
            id, file, user_id, "accreditation_logo_path", "upload_accreditation_logo"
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

    @staticmethod
    def _to_admin_user_response(u: User) -> UserResponse:
        return UserResponse(
            id=u.id,
            user_code=u.user_code,
            email=u.email,
            full_name=u.full_name,
            phone=u.phone,
            role_id=u.role_id,
            role_name=UserRole.HOSPITAL_ADMIN,
            hospital_id=u.hospital_id,
            hospital_name=(u.hospital.name if getattr(u, "hospital", None) else None),
            profile_image=u.profile_image,
            gender=u.gender,
            date_of_birth=u.date_of_birth,
            is_active=u.is_active,
            status="active" if u.is_active else "inactive",
            is_verified=u.is_verified,
            last_login=u.last_login,
            created_at=u.created_at,
            updated_at=u.updated_at,
        )

    async def list_hospital_admins(
        self,
        search: str | None = None,
        status: str | None = None,
    ) -> list[UserResponse]:
        admins = await self.repo.list_admins(search=search, status=status)
        return [self._to_admin_user_response(u) for u in admins]

    async def list_hospital_admins_with_counts(
        self,
        page: int = 1,
        size: int = 100,
        search: str | None = None,
        status: str | None = None,
    ) -> HospitalAdminListWithCountsResponse:
        import math

        skip = (page - 1) * size
        admins = await self.repo.list_admins(
            search=search, status=status, skip=skip, limit=size
        )
        matched_total = await self.repo.count_admins(search=search, status=status)
        counts = await self.repo.get_admin_counts()
        pages = math.ceil(matched_total / size) if matched_total > 0 else 0
        return HospitalAdminListWithCountsResponse(
            items=[self._to_admin_user_response(u) for u in admins],
            total=matched_total,
            page=page,
            size=size,
            pages=pages,
            total_admins=counts["total_admins"],
            active_admins=counts["active_admins"],
            inactive_admins=counts["inactive_admins"],
        )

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
