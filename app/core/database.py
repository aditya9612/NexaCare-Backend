from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.SQLALCHEMY_ECHO,
    pool_pre_ping=False,  # aiomysql async ping() incompatible with SQLAlchemy pre-ping
    pool_recycle=3600,
    pool_size=5,
    max_overflow=10,
)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


def run_migrations():
    """Run Alembic in a subprocess to avoid async/sync engine conflicts on Windows."""
    import logging
    import subprocess
    import sys
    from pathlib import Path

    logger = logging.getLogger("nexacare.db")
    project_root = Path(__file__).resolve().parents[2]
    try:
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode != 0:
            logger.warning(
                "Alembic auto-migration failed (exit %s): %s",
                result.returncode,
                (result.stderr or result.stdout or "").strip(),
            )
        else:
            logger.info("Alembic database migrations successfully upgraded to head.")
    except Exception as e:
        logger.warning("Alembic auto-migration failed: %s", e)


async def init_db():
    # run_migrations()  # Disabled auto-migration on server startup

    from app.models import (  # noqa: F401
        analytics_model,
        appointment_model,
        appointment_setting,
        audit_log_model,
        bed_allocation_model,
        icu_telemetry_model,
        billing_model,
        chat_model,
        department_model,
        doctor_model,
        inventory_model,
        lab_model,
        nurse_model,
        patient_model,
        referrer_model,
        permission_model,
        pharmacy_model,
        refresh_token_model,
        role_model,
        user_model,
        voice_model,
        hospital_voice_model,
        knowledge_embedding_model,
        whatsapp_model,
        expense_model,
        vendor_model,
        doctor_medical_record_model,
    )

    # Enabled select auto-seeding on server startup
    async with AsyncSessionLocal() as session:
        try:
            # Ensure any missing columns are created before running seeds/queries
            from sqlalchemy import text
            for col_stmt in [
                "ALTER TABLE patient_vitals ADD COLUMN notes TEXT NULL",
                "ALTER TABLE emergency_alerts ADD COLUMN status VARCHAR(50) DEFAULT 'pending'",
                "ALTER TABLE emergency_alerts ADD COLUMN acknowledged_at DATETIME NULL",
                "ALTER TABLE emergency_alerts ADD COLUMN acknowledged_by INT NULL",
                "ALTER TABLE lab_reports ADD COLUMN technician_verified_by INT NULL",
                "ALTER TABLE lab_reports ADD COLUMN technician_verified_at DATETIME NULL",
                "ALTER TABLE lab_reports ADD COLUMN technician_remarks TEXT NULL",
                "ALTER TABLE lab_reports ADD COLUMN doctor_verified_by INT NULL",
                "ALTER TABLE lab_reports ADD COLUMN doctor_verified_at DATETIME NULL",
                "ALTER TABLE lab_reports ADD COLUMN doctor_remarks TEXT NULL",
                "ALTER TABLE transaction_history ADD COLUMN hospital_id INT NULL",
                "ALTER TABLE room_tariffs ADD COLUMN hospital_id INT NULL",
                "ALTER TABLE room_tariffs DROP INDEX ix_room_tariffs_room_type",
                "ALTER TABLE room_tariffs ADD UNIQUE KEY uq_room_tariffs_hospital_room_type (hospital_id, room_type)",
                "ALTER TABLE roles ADD COLUMN hospital_id INT NULL",
                "ALTER TABLE roles ADD COLUMN base_role_type VARCHAR(50) NULL",
                "ALTER TABLE roles ADD COLUMN is_system TINYINT(1) NOT NULL DEFAULT 0",
                """CREATE TABLE IF NOT EXISTS role_permission_overrides (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    hospital_id INT NOT NULL,
                    role_id INT NOT NULL,
                    permission_id INT NOT NULL,
                    is_granted TINYINT(1) NOT NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_hospital_role_override (hospital_id, role_id, permission_id),
                    KEY ix_role_overrides_lookup (hospital_id, role_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
                """CREATE TABLE IF NOT EXISTS hospital_modules (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    hospital_id INT NOT NULL,
                    module_code VARCHAR(100) NOT NULL,
                    is_active TINYINT(1) NOT NULL DEFAULT 1,
                    status VARCHAR(50) NOT NULL DEFAULT 'active',
                    activated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_hospital_module (hospital_id, module_code),
                    KEY ix_hospital_modules_lookup (hospital_id, is_active)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
                """CREATE TABLE IF NOT EXISTS lab_report_share_logs (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    hospital_id INT NULL,
                    report_id INT NOT NULL,
                    patient_id INT NOT NULL,
                    sharing_method VARCHAR(30) NOT NULL,
                    recipient_details VARCHAR(255) NOT NULL,
                    shared_by INT NULL,
                    shared_at DATETIME NOT NULL,
                    delivery_status VARCHAR(30) NOT NULL,
                    failure_reason TEXT NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    KEY ix_lab_report_share_logs_hospital_id (hospital_id),
                    KEY ix_lab_report_share_logs_report_id (report_id),
                    KEY ix_lab_report_share_logs_patient_id (patient_id),
                    KEY ix_lab_report_share_logs_sharing_method (sharing_method),
                    KEY ix_lab_report_share_logs_shared_by (shared_by),
                    KEY ix_lab_report_share_logs_shared_at (shared_at),
                    KEY ix_lab_report_share_logs_delivery_status (delivery_status),
                    CONSTRAINT fk_lab_share_hospital FOREIGN KEY (hospital_id) REFERENCES hospitals(id) ON DELETE SET NULL,
                    CONSTRAINT fk_lab_share_report FOREIGN KEY (report_id) REFERENCES lab_reports(id) ON DELETE CASCADE,
                    CONSTRAINT fk_lab_share_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
                    CONSTRAINT fk_lab_share_user FOREIGN KEY (shared_by) REFERENCES users(id) ON DELETE SET NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
                "ALTER TABLE patients DROP FOREIGN KEY fk_patients_referred_by_id",
                "RENAME TABLE referrers TO patient_referrers",
                """CREATE TABLE IF NOT EXISTS patient_referrers (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    hospital_id INT NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    phone VARCHAR(20) NULL,
                    phone_key VARCHAR(10) NULL,
                    type VARCHAR(20) NOT NULL DEFAULT 'OTHER',
                    internal_doctor_id INT NULL,
                    notes TEXT NULL,
                    is_deleted TINYINT(1) NOT NULL DEFAULT 0,
                    deleted_at DATETIME NULL,
                    created_at DATETIME NULL,
                    updated_at DATETIME NULL,
                    UNIQUE KEY uq_patient_referrers_hospital_phone_key (hospital_id, phone_key),
                    UNIQUE KEY uq_patient_referrers_hospital_doctor (hospital_id, internal_doctor_id),
                    KEY ix_patient_referrers_hospital_id (hospital_id),
                    KEY ix_patient_referrers_name (name),
                    KEY ix_patient_referrers_phone_key (phone_key),
                    KEY ix_patient_referrers_type (type)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
                "ALTER TABLE patients ADD COLUMN referred_by_id INT NULL",
                "ALTER TABLE patients ADD COLUMN referral_notes TEXT NULL",
                "ALTER TABLE patients ADD INDEX ix_patients_referred_by_id (referred_by_id)",
                """ALTER TABLE patients ADD CONSTRAINT fk_patients_referred_by_id
                    FOREIGN KEY (referred_by_id) REFERENCES patient_referrers(id) ON DELETE SET NULL""",
            ]:
                try:
                    await session.execute(text(col_stmt))
                    await session.commit()
                except Exception:
                    await session.rollback()

            # Backfill transaction_history.hospital_id from respective source tables if null
            for backfill_stmt in [
                "UPDATE transaction_history th JOIN expenses e ON th.source_id = e.id AND th.source_module = 'expenses' SET th.hospital_id = e.hospital_id WHERE th.hospital_id IS NULL",
                "UPDATE transaction_history th JOIN payments p ON th.source_id = p.id AND th.source_module IN ('payments', 'refunds') JOIN billings b ON p.billing_id = b.id SET th.hospital_id = b.hospital_id WHERE th.hospital_id IS NULL",
                "UPDATE transaction_history th JOIN billings b ON th.source_id = b.id AND th.source_module = 'billing' SET th.hospital_id = b.hospital_id WHERE th.hospital_id IS NULL",
                "UPDATE transaction_history th JOIN pharmacy_invoices pi ON th.source_id = pi.id AND th.source_module = 'pharmacy_billing' SET th.hospital_id = pi.hospital_id WHERE th.hospital_id IS NULL",
                "UPDATE transaction_history th JOIN purchases pu ON th.source_id = pu.id AND th.source_module = 'pharmacy_purchases' SET th.hospital_id = pu.hospital_id WHERE th.hospital_id IS NULL",
                "UPDATE inventory_items ii JOIN warehouses w ON ii.warehouse_id = w.id SET ii.hospital_id = w.hospital_id WHERE ii.hospital_id IS NULL AND w.hospital_id IS NOT NULL",
                "UPDATE inventory_items ii JOIN departments d ON ii.department_id = d.department_id SET ii.hospital_id = d.hospital_id WHERE ii.hospital_id IS NULL AND d.hospital_id IS NOT NULL",
            ]:
                try:
                    await session.execute(text(backfill_stmt))
                    await session.commit()
                except Exception:
                    await session.rollback()

            print("Running seed_roles...")
            await _seed_roles_and_permissions(session)

            print("Running module-specific permission seeds...")
            await _seed_phase3_permissions(session)
            await _seed_bed_allocation_permissions(session)
            await _seed_icu_telemetry_permissions(session)
            await _seed_patient_permissions(session)
            await _seed_lab_technician_permissions(session)
            await _seed_doctor_and_pharmacist_lab_permissions(session)
            await _seed_expense_permissions(session)
            await _seed_doctor_medical_records_and_inventory_permissions(session)

            print("Running default super admin seed...")
            await _seed_default_super_admin(session)

            await session.commit()
        except Exception as e:
            import asyncio
            from app.core.logger import logger
            await asyncio.to_thread(logger.error, "DB Init failed: %s", e, exc_info=True)
            await session.rollback()
            raise


async def _seed_roles_and_permissions(session: AsyncSession) -> None:
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    role_names = list(UserRole.ALL)
    role_archetype_map = {
        UserRole.DOCTOR: "DOCTOR",
        UserRole.NURSE: "NURSE",
        UserRole.RECEPTIONIST: "RECEPTIONIST",
        UserRole.PHARMACIST: "PHARMACIST",
        UserRole.LAB_TECHNICIAN: "LAB_TECHNICIAN",
        UserRole.ACCOUNTANT: "ACCOUNTANT",
        UserRole.HOSPITAL_ADMIN: "HOSPITAL_ADMIN",
        UserRole.SUPER_ADMIN: "SUPER_ADMIN",
        UserRole.PATIENT: "PATIENT",
    }

    # Load existing global/system roles
    existing_roles_res = await session.execute(select(Role).where(Role.hospital_id.is_(None)))
    existing_roles = {r.name: r for r in existing_roles_res.scalars().all()}

    roles = {}
    for name in role_names:
        archetype = role_archetype_map.get(name)
        if name not in existing_roles:
            role_obj = Role(
                name=name,
                description=f"{name} role",
                hospital_id=None,
                base_role_type=archetype,
                is_system=True,
            )
            session.add(role_obj)
            roles[name] = role_obj
        else:
            role_obj = existing_roles[name]
            if not role_obj.is_system:
                role_obj.is_system = True
            if role_obj.base_role_type is None and archetype:
                role_obj.base_role_type = archetype
            roles[name] = role_obj
    await session.flush()

    resources = [
        "users", "roles", "permissions", "patients", "doctors", "nurses", "staff", "appointments", "dashboard",
        "billing", "pharmacy", "lab", "inventory",
        "ai_chat", "voice_reminder", "whatsapp", "analytics", "departments",
        "bed_allocation", "icu_telemetry", "expense", "vendor",
        "discharges", "email", "clinical_records",
    ]
    actions = [
        PermissionAction.CREATE,
        PermissionAction.READ,
        PermissionAction.UPDATE,
        PermissionAction.DELETE,
        PermissionAction.EXPORT,
        PermissionAction.APPROVE,
        PermissionAction.ASSIGN,
        PermissionAction.SHARE,
    ]

    # Load existing permissions
    existing_perms_res = await session.execute(select(Permission))
    existing_perms = {p.name: p for p in existing_perms_res.scalars().all()}

    permissions_map: dict[str, Permission] = {}
    for resource in resources:
        for action in actions:
            perm_name = f"{resource}:{action}"
            if perm_name not in existing_perms:
                perm_obj = Permission(
                    name=perm_name,
                    resource=resource,
                    action=action,
                    description=f"{action} {resource}",
                )
                session.add(perm_obj)
                permissions_map[perm_name] = perm_obj
            else:
                permissions_map[perm_name] = existing_perms[perm_name]
    await session.flush()

    # Load existing role permissions to avoid duplicate inserts
    existing_rp_res = await session.execute(select(RolePermission.role_id, RolePermission.permission_id))
    existing_rp = {(rp[0], rp[1]) for rp in existing_rp_res.all()}

    def _grant(role_obj: Role | None, res_name: str, act_list: list[str]):
        if not role_obj:
            return
        for act in act_list:
            p_name = f"{res_name}:{act}"
            p_obj = permissions_map.get(p_name)
            if p_obj and (role_obj.id, p_obj.id) not in existing_rp:
                session.add(RolePermission(role_id=role_obj.id, permission_id=p_obj.id))
                existing_rp.add((role_obj.id, p_obj.id))

    # 1. Super Admin & Hospital Admin (All Permissions)
    super_admin = roles.get(UserRole.SUPER_ADMIN) or next((r for r in roles.values() if r.name and r.name.lower().replace("_", " ").strip() == "super admin"), None)
    hospital_admin = roles.get(UserRole.HOSPITAL_ADMIN) or next((r for r in roles.values() if r.name and r.name.lower().replace("_", " ").strip() == "hospital admin"), None)

    all_db_perms_res = await session.execute(select(Permission))
    for perm in all_db_perms_res.scalars().all():
        if super_admin and (super_admin.id, perm.id) not in existing_rp:
            session.add(RolePermission(role_id=super_admin.id, permission_id=perm.id))
            existing_rp.add((super_admin.id, perm.id))
        if hospital_admin and (hospital_admin.id, perm.id) not in existing_rp:
            session.add(RolePermission(role_id=hospital_admin.id, permission_id=perm.id))
            existing_rp.add((hospital_admin.id, perm.id))

    # 2. Doctor Role Permissions
    doc_role = roles.get(UserRole.DOCTOR)
    if doc_role:
        _grant(doc_role, "appointments", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.APPROVE])
        _grant(doc_role, "patients", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])
        _grant(doc_role, "doctors", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE])
        _grant(doc_role, "inventory", [PermissionAction.READ])
        _grant(doc_role, "nurses", [PermissionAction.READ])
        _grant(doc_role, "departments", [PermissionAction.READ])
        _grant(doc_role, "dashboard", [PermissionAction.READ])
        _grant(doc_role, "pharmacy", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])
        _grant(doc_role, "lab", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE, PermissionAction.APPROVE])
        _grant(doc_role, "bed_allocation", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.ASSIGN])
        _grant(doc_role, "icu_telemetry", [PermissionAction.READ, PermissionAction.UPDATE])
        _grant(doc_role, "ai_chat", [PermissionAction.CREATE, PermissionAction.READ])
        _grant(doc_role, "billing", [PermissionAction.READ])
        _grant(doc_role, "discharges", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.APPROVE])
        _grant(doc_role, "clinical_records", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])

    # 3. Receptionist Role Permissions
    rec_role = roles.get(UserRole.RECEPTIONIST)
    if rec_role:
        _grant(rec_role, "appointments", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE, PermissionAction.APPROVE])
        _grant(rec_role, "patients", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])
        _grant(rec_role, "doctors", [PermissionAction.READ])
        _grant(rec_role, "nurses", [PermissionAction.READ])
        _grant(rec_role, "departments", [PermissionAction.READ])
        _grant(rec_role, "billing", [PermissionAction.CREATE, PermissionAction.READ])
        _grant(rec_role, "bed_allocation", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.ASSIGN])
        _grant(rec_role, "dashboard", [PermissionAction.READ])
        _grant(rec_role, "pharmacy", [PermissionAction.READ])
        _grant(rec_role, "discharges", [PermissionAction.READ])

    # 4. Nurse Role Permissions
    nurse_role = roles.get(UserRole.NURSE)
    if nurse_role:
        _grant(nurse_role, "appointments", [PermissionAction.READ, PermissionAction.UPDATE])
        _grant(nurse_role, "patients", [PermissionAction.READ, PermissionAction.UPDATE])
        _grant(nurse_role, "doctors", [PermissionAction.READ])
        _grant(nurse_role, "nurses", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE])
        _grant(nurse_role, "departments", [PermissionAction.READ])
        _grant(nurse_role, "bed_allocation", [PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.ASSIGN])
        _grant(nurse_role, "icu_telemetry", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])
        _grant(nurse_role, "pharmacy", [PermissionAction.READ])
        _grant(nurse_role, "dashboard", [PermissionAction.READ])
        _grant(nurse_role, "billing", [PermissionAction.READ])
        _grant(nurse_role, "discharges", [PermissionAction.READ])
        _grant(nurse_role, "clinical_records", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])

    # 5. Accountant Role Permissions
    acc_role = roles.get(UserRole.ACCOUNTANT)
    if acc_role:
        _grant(acc_role, "billing", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE, PermissionAction.EXPORT, PermissionAction.APPROVE])
        _grant(acc_role, "expense", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE, PermissionAction.EXPORT, PermissionAction.APPROVE])
        _grant(acc_role, "vendor", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE])
        _grant(acc_role, "appointments", [PermissionAction.READ])
        _grant(acc_role, "patients", [PermissionAction.READ])
        _grant(acc_role, "dashboard", [PermissionAction.READ])

    # 6. Pharmacist Role Permissions
    pharm_role = roles.get(UserRole.PHARMACIST)
    if pharm_role:
        _grant(pharm_role, "pharmacy", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE, PermissionAction.APPROVE, PermissionAction.EXPORT])
        _grant(pharm_role, "inventory", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE])
        _grant(pharm_role, "patients", [PermissionAction.READ])
        _grant(pharm_role, "doctors", [PermissionAction.READ])
        _grant(pharm_role, "lab", [PermissionAction.READ])
        _grant(pharm_role, "dashboard", [PermissionAction.READ])

    # 7. Lab Technician Role Permissions
    lab_role = roles.get(UserRole.LAB_TECHNICIAN)
    if lab_role:
        _grant(lab_role, "lab", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.DELETE, PermissionAction.APPROVE, PermissionAction.EXPORT, PermissionAction.ASSIGN, PermissionAction.SHARE])
        _grant(lab_role, "patients", [PermissionAction.READ])
        _grant(lab_role, "doctors", [PermissionAction.READ])
        _grant(lab_role, "departments", [PermissionAction.READ])
        _grant(lab_role, "dashboard", [PermissionAction.READ])

    # 8. Patient Role Permissions
    pat_role = roles.get(UserRole.PATIENT)
    if pat_role:
        _grant(pat_role, "appointments", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])
        _grant(pat_role, "patients", [PermissionAction.READ, PermissionAction.UPDATE])
        _grant(pat_role, "doctors", [PermissionAction.READ])
        _grant(pat_role, "departments", [PermissionAction.READ])
        _grant(pat_role, "dashboard", [PermissionAction.READ])
        _grant(pat_role, "nurses", [PermissionAction.READ])
        _grant(pat_role, "pharmacy", [PermissionAction.READ])
        _grant(pat_role, "lab", [PermissionAction.READ])
        _grant(pat_role, "billing", [PermissionAction.READ])
        _grant(pat_role, "discharges", [PermissionAction.READ])
        _grant(pat_role, "icu_telemetry", [PermissionAction.READ])
        _grant(pat_role, "ai_chat", [PermissionAction.CREATE, PermissionAction.READ, PermissionAction.UPDATE])
        _grant(pat_role, "voice_reminder", [PermissionAction.READ])



async def _seed_phase3_permissions(session: AsyncSession) -> None:
    """Add Phase 3 permissions to existing deployments."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    phase3_resources = ["ai_chat", "voice_reminder", "whatsapp", "analytics"]
    actions = [
        PermissionAction.CREATE,
        PermissionAction.READ,
        PermissionAction.UPDATE,
        PermissionAction.DELETE,
        PermissionAction.EXPORT,
        PermissionAction.APPROVE,
        PermissionAction.ASSIGN,
    ]

    result = await session.execute(select(Role).where(Role.name == UserRole.SUPER_ADMIN))
    super_admin = result.scalar_one_or_none()
    if not super_admin:
        return

    result = await session.execute(select(Role).where(Role.name == UserRole.HOSPITAL_ADMIN))
    hospital_admin = result.scalar_one_or_none()

    for resource in phase3_resources:
        for action in actions:
            perm_name = f"{resource}:{action}"
            existing = await session.execute(select(Permission).where(Permission.name == perm_name))
            perm = existing.scalar_one_or_none()
            if not perm:
                perm = Permission(
                    name=perm_name,
                    resource=resource,
                    action=action,
                    description=f"{action} {resource}",
                )
                session.add(perm)
                await session.flush()

            for role in (super_admin, hospital_admin):
                if not role:
                    continue
                rp = await session.execute(
                    select(RolePermission).where(
                        RolePermission.role_id == role.id,
                        RolePermission.permission_id == perm.id,
                    )
                )
                if not rp.scalar_one_or_none():
                    session.add(RolePermission(role_id=role.id, permission_id=perm.id))


async def _seed_patient_permissions(session: AsyncSession) -> None:
    """Grant Patient role permissions for portal dashboard, clinical records, appointments, billing, and AI chat."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    result = await session.execute(select(Role).where(Role.name == UserRole.PATIENT))
    patient_roles = list(result.scalars().all())
    if not patient_roles:
        return

    patient_grants = [
        ("ai_chat", PermissionAction.CREATE),
        ("ai_chat", PermissionAction.READ),
        ("ai_chat", PermissionAction.UPDATE),
        ("appointments", PermissionAction.CREATE),
        ("appointments", PermissionAction.READ),
        ("appointments", PermissionAction.UPDATE),
        ("billing", PermissionAction.READ),
        ("dashboard", PermissionAction.READ),
        ("departments", PermissionAction.READ),
        ("discharges", PermissionAction.READ),
        ("doctors", PermissionAction.READ),
        ("icu_telemetry", PermissionAction.READ),
        ("lab", PermissionAction.READ),
        ("nurses", PermissionAction.READ),
        ("patients", PermissionAction.READ),
        ("patients", PermissionAction.UPDATE),
        ("pharmacy", PermissionAction.READ),
        ("voice_reminder", PermissionAction.READ),
    ]

    for resource, action in patient_grants:
        perm_name = f"{resource}:{action}"
        result = await session.execute(select(Permission).where(Permission.name == perm_name))
        perm = result.scalar_one_or_none()
        if not perm:
            perm = Permission(
                name=perm_name,
                resource=resource,
                action=action,
                description=f"{action} {resource}",
            )
            session.add(perm)
            await session.flush()
        for patient_role in patient_roles:
            rp = await session.execute(
                select(RolePermission).where(
                    RolePermission.role_id == patient_role.id,
                    RolePermission.permission_id == perm.id,
                )
            )
            if not rp.scalar_one_or_none():
                session.add(RolePermission(role_id=patient_role.id, permission_id=perm.id))

async def _seed_bed_allocation_permissions(session: AsyncSession) -> None:
    """Seed permissions for the Bed Allocation & Hospital Infrastructure module."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    resource = "bed_allocation"
    actions = [
        PermissionAction.CREATE,
        PermissionAction.READ,
        PermissionAction.UPDATE,
        PermissionAction.DELETE,
        PermissionAction.EXPORT,
        PermissionAction.APPROVE,
        PermissionAction.ASSIGN,
    ]

    # Create permissions if they don't exist
    perms = []
    for action in actions:
        perm_name = f"{resource}:{action}"
        existing = await session.execute(select(Permission).where(Permission.name == perm_name))
        perm = existing.scalar_one_or_none()
        if not perm:
            perm = Permission(
                name=perm_name,
                resource=resource,
                action=action,
                description=f"{action} {resource}",
            )
            session.add(perm)
            await session.flush()
        perms.append(perm)

    # Roles that should receive all bed allocation permissions
    admin_role_names = [UserRole.SUPER_ADMIN, UserRole.HOSPITAL_ADMIN]
    for r_name in admin_role_names:
        result = await session.execute(select(Role).where(Role.name == r_name))
        role = result.scalar_one_or_none()
        if role:
            for perm in perms:
                rp = await session.execute(
                    select(RolePermission).where(
                        RolePermission.role_id == role.id,
                        RolePermission.permission_id == perm.id,
                    )
                )
                if not rp.scalar_one_or_none():
                    session.add(RolePermission(role_id=role.id, permission_id=perm.id))

    # Roles that should receive read/update/create/assign permissions
    clinical_role_names = [UserRole.DOCTOR, UserRole.NURSE, UserRole.RECEPTIONIST]
    clinical_actions = {PermissionAction.READ, PermissionAction.UPDATE, PermissionAction.CREATE, PermissionAction.ASSIGN}
    for r_name in clinical_role_names:
        result = await session.execute(select(Role).where(Role.name == r_name))
        role = result.scalar_one_or_none()
        if role:
            for perm in perms:
                if perm.action in clinical_actions:
                    rp = await session.execute(
                        select(RolePermission).where(
                            RolePermission.role_id == role.id,
                            RolePermission.permission_id == perm.id,
                        )
                    )
                    if not rp.scalar_one_or_none():
                        session.add(RolePermission(role_id=role.id, permission_id=perm.id))


async def _seed_icu_telemetry_permissions(session: AsyncSession) -> None:
    """Seed permissions for ICU telemetry module."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    resource = "icu_telemetry"
    actions = [
        PermissionAction.CREATE,
        PermissionAction.READ,
        PermissionAction.UPDATE,
        PermissionAction.DELETE,
        PermissionAction.EXPORT,
        PermissionAction.APPROVE,
        PermissionAction.ASSIGN,
    ]

    perms = []
    for action in actions:
        perm_name = f"{resource}:{action}"
        existing = await session.execute(select(Permission).where(Permission.name == perm_name))
        perm = existing.scalar_one_or_none()
        if not perm:
            perm = Permission(
                name=perm_name,
                resource=resource,
                action=action,
                description=f"{action} {resource}",
            )
            session.add(perm)
            await session.flush()
        perms.append(perm)

    admin_role_names = [UserRole.SUPER_ADMIN, UserRole.HOSPITAL_ADMIN]
    for r_name in admin_role_names:
        result = await session.execute(select(Role).where(Role.name == r_name))
        role = result.scalar_one_or_none()
        if role:
            for perm in perms:
                rp = await session.execute(
                    select(RolePermission).where(
                        RolePermission.role_id == role.id,
                        RolePermission.permission_id == perm.id,
                    )
                )
                if not rp.scalar_one_or_none():
                    session.add(RolePermission(role_id=role.id, permission_id=perm.id))

    clinical_role_names = [UserRole.DOCTOR, UserRole.NURSE]
    clinical_actions = {PermissionAction.READ, PermissionAction.UPDATE}
    for r_name in clinical_role_names:
        result = await session.execute(select(Role).where(Role.name == r_name))
        role = result.scalar_one_or_none()
        if role:
            for perm in perms:
                if perm.action in clinical_actions:
                    rp = await session.execute(
                        select(RolePermission).where(
                            RolePermission.role_id == role.id,
                            RolePermission.permission_id == perm.id,
                        )
                    )
                    if not rp.scalar_one_or_none():
                        session.add(RolePermission(role_id=role.id, permission_id=perm.id))


async def _seed_default_super_admin(session: AsyncSession) -> None:
    """Ensure bootstrap Super Admin exists and can log in (fixes stale / manual DB rows)."""
    if not settings.SEED_SUPER_ADMIN:
        return

    from app.core.constants import UserRole
    from app.core.logger import logger
    from app.core.security import get_password_hash, verify_password
    from app.models.role_model import Role
    from app.models.user_model import User
    from app.utils.helpers import generate_user_code

    result = await session.execute(select(Role).where(Role.name == UserRole.SUPER_ADMIN))
    role = result.scalar_one_or_none()
    if not role:
        logger.warning("Super Admin role missing; cannot seed bootstrap admin.")
        return

    email = settings.SEED_SUPER_ADMIN_EMAIL.strip().lower()
    seed_pw = settings.SEED_SUPER_ADMIN_PASSWORD

    allow_resync = settings.SEED_SUPER_ADMIN_RESYNC_PASSWORD or (
        settings.APP_ENV.lower() not in ("production", "prod")
    )

    result = await session.execute(select(User).where(func.lower(User.email) == email))
    user = result.scalar_one_or_none()

    if not user:
        session.add(
            User(
                user_code=generate_user_code(),
                email=email,
                hashed_password=get_password_hash(seed_pw),
                full_name="System Administrator",
                role_id=role.id,
                is_active=True,
                is_verified=True,
            )
        )
        logger.info("Bootstrap Super Admin created for %s", email)
        return

    if user.role_id != role.id:
        logger.warning(
            "SEED_SUPER_ADMIN_EMAIL %s is already used by a non-Super-Admin account; "
            "use another email for SEED_SUPER_ADMIN_EMAIL or delete/rename that user.",
            email,
        )
        return

    changed = False
    if not user.is_active or not user.is_verified:
        user.is_active = True
        user.is_verified = True
        changed = True

    pw_ok = False
    if user.hashed_password:
        try:
            pw_ok = verify_password(seed_pw, user.hashed_password)
        except (ValueError, TypeError):
            pw_ok = False

    if not pw_ok and allow_resync:
        user.hashed_password = get_password_hash(seed_pw)
        changed = True
        logger.info(
            "Bootstrap Super Admin password was synchronized from settings for %s "
            "(non-production APP_ENV or SEED_SUPER_ADMIN_RESYNC_PASSWORD).",
            email,
        )
    elif not pw_ok:
        logger.warning(
            "Super Admin %s exists but the password in the DB does not match "
            "SEED_SUPER_ADMIN_PASSWORD. Set SEED_SUPER_ADMIN_RESYNC_PASSWORD=true once, "
            "or reset the password via /auth/reset-password.",
            email,
        )

    if changed:
        await session.flush()


async def _seed_nurse_adesh(session: AsyncSession) -> None:
    """Ensure the specific nurse user adesh.kale@staff.com exists, is active/verified, and has a Nurse profile."""
    from app.core.constants import UserRole
    from app.core.logger import logger
    from app.core.security import get_password_hash
    from app.models.role_model import Role
    from app.models.user_model import User
    from app.models.nurse_model import Nurse
    from app.utils.helpers import generate_user_code

    # 1. Find the Nurse role
    result = await session.execute(select(Role).where(Role.name == UserRole.NURSE))
    role = result.scalar_one_or_none()
    if not role:
        logger.warning("Nurse role missing; cannot seed adesh.kale@staff.com.")
        return

    email = "adesh.kale@staff.com"
    result = await session.execute(select(User).where(func.lower(User.email) == email))
    user = result.scalar_one_or_none()

    if not user:
        user = User(
            user_code=generate_user_code(),
            email=email,
            hashed_password=get_password_hash("123456"),
            full_name="Adesh Kale",
            role_id=role.id,
            is_active=True,
            is_verified=True,
        )
        session.add(user)
        await session.flush()
        logger.info("Nurse user created for %s", email)
    else:
        # Ensure user is active, verified, and has the right role (do NOT reset existing password)
        user.is_active = True
        user.is_verified = True
        user.role_id = role.id
        await session.flush()

    # 2. Ensure Nurse profile exists
    result_nurse = await session.execute(select(Nurse).where(Nurse.user_id == user.id))
    nurse = result_nurse.scalar_one_or_none()
    if not nurse:
        nurse = Nurse(
            nurse_code=f"N-{user.user_code}",
            user_id=user.id,
            license_number="LIC-ADESHKALE-123",
            shift="Day Shift (07:00 AM - 07:00 PM)",
        )
        session.add(nurse)
        await session.flush()
        logger.info("Nurse profile created for %s", email)


async def _seed_expense_permissions(session: AsyncSession) -> None:
    """Seed permissions for the Expense Management & Vendor modules and assign to Admin and Accountant roles."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    resources = ["expense", "vendor"]
    actions = [
        PermissionAction.CREATE,
        PermissionAction.READ,
        PermissionAction.UPDATE,
        PermissionAction.DELETE,
        PermissionAction.EXPORT,
        PermissionAction.APPROVE,
        PermissionAction.ASSIGN,
    ]

    # Create permissions if they don't exist
    perms = []
    for resource in resources:
        for action in actions:
            perm_name = f"{resource}:{action}"
            existing = await session.execute(select(Permission).where(Permission.name == perm_name))
            perm = existing.scalar_one_or_none()
            if not perm:
                perm = Permission(
                    name=perm_name,
                    resource=resource,
                    action=action,
                    description=f"{action} {resource}",
                )
                session.add(perm)
                await session.flush()
            perms.append(perm)

    # Roles to receive all expense and vendor permissions: Super Admin, Hospital Admin, Accountant
    target_roles = [UserRole.SUPER_ADMIN, UserRole.HOSPITAL_ADMIN, UserRole.ACCOUNTANT]
    for r_name in target_roles:
        result = await session.execute(select(Role).where(Role.name == r_name))
        role = result.scalar_one_or_none()
        if role:
            for perm in perms:
                rp = await session.execute(
                    select(RolePermission).where(
                        RolePermission.role_id == role.id,
                        RolePermission.permission_id == perm.id,
                    )
                )
                if not rp.scalar_one_or_none():
                    session.add(RolePermission(role_id=role.id, permission_id=perm.id))


async def _seed_lab_technician_permissions(session: AsyncSession) -> None:
    """Grant Lab Technician role permissions for lab operations, patients, doctors, and departments."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    result = await session.execute(select(Role).where(Role.name == UserRole.LAB_TECHNICIAN))
    tech_role = result.scalar_one_or_none()
    if not tech_role:
        return

    tech_grants = [
        # Lab permissions
        ("lab", PermissionAction.CREATE),
        ("lab", PermissionAction.READ),
        ("lab", PermissionAction.UPDATE),
        ("lab", PermissionAction.DELETE),
        ("lab", PermissionAction.EXPORT),
        ("lab", PermissionAction.APPROVE),
        ("lab", PermissionAction.ASSIGN),
        ("lab", PermissionAction.SHARE),
        # Read-only associations needed for lookup/validation in lab service
        ("patients", PermissionAction.READ),
        ("doctors", PermissionAction.READ),
        ("departments", PermissionAction.READ),
    ]

    for resource, action in tech_grants:
        action_value = action.value if hasattr(action, "value") else action
        perm_name = f"{resource}:{action_value}"
        result = await session.execute(select(Permission).where(Permission.name == perm_name))
        perm = result.scalar_one_or_none()
        if not perm:
            continue

        rp = await session.execute(
            select(RolePermission).where(
                RolePermission.role_id == tech_role.id,
                RolePermission.permission_id == perm.id,
            )
        )
        if not rp.scalar_one_or_none():
            session.add(RolePermission(role_id=tech_role.id, permission_id=perm.id))


async def _seed_doctor_and_pharmacist_lab_permissions(session: AsyncSession) -> None:
    """Grant Doctor and Pharmacist role permissions for lab report create, read, and delete operations."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    target_roles = [UserRole.DOCTOR, UserRole.PHARMACIST]
    lab_grants = [
        ("lab", PermissionAction.CREATE),
        ("lab", PermissionAction.READ),
        ("lab", PermissionAction.DELETE),
    ]

    for role_name in target_roles:
        result = await session.execute(select(Role).where(Role.name == role_name))
        role = result.scalar_one_or_none()
        if not role:
            continue

        for resource, action in lab_grants:
            action_value = action.value if hasattr(action, "value") else action
            perm_name = f"{resource}:{action_value}"
            result = await session.execute(select(Permission).where(Permission.name == perm_name))
            perm = result.scalar_one_or_none()
            if not perm:
                continue

            rp = await session.execute(
                select(RolePermission).where(
                    RolePermission.role_id == role.id,
                    RolePermission.permission_id == perm.id,
                )
            )
            if not rp.scalar_one_or_none():
                session.add(RolePermission(role_id=role.id, permission_id=perm.id))


async def _seed_doctor_medical_records_and_inventory_permissions(session: AsyncSession) -> None:
    """Grant Doctor role permissions for medical records (doctors: create, read, update, delete) and inventory (inventory: read)."""
    from app.core.constants import PermissionAction, UserRole
    from app.models.permission_model import Permission
    from app.models.role_model import Role, RolePermission

    result = await session.execute(select(Role).where(Role.name == UserRole.DOCTOR))
    doc_role = result.scalar_one_or_none()
    if not doc_role:
        return

    doc_grants = [
        ("doctors", PermissionAction.CREATE),
        ("doctors", PermissionAction.READ),
        ("doctors", PermissionAction.UPDATE),
        ("doctors", PermissionAction.DELETE),
        ("inventory", PermissionAction.READ),
    ]

    for resource, action in doc_grants:
        action_value = action.value if hasattr(action, "value") else action
        perm_name = f"{resource}:{action_value}"
        result = await session.execute(select(Permission).where(Permission.name == perm_name))
        perm = result.scalar_one_or_none()
        if not perm:
            perm = Permission(
                name=perm_name,
                resource=resource,
                action=action,
                description=f"{action_value} {resource}",
            )
            session.add(perm)
            await session.flush()

        rp = await session.execute(
            select(RolePermission).where(
                RolePermission.role_id == doc_role.id,
                RolePermission.permission_id == perm.id,
            )
        )
        if not rp.scalar_one_or_none():
            session.add(RolePermission(role_id=doc_role.id, permission_id=perm.id))
