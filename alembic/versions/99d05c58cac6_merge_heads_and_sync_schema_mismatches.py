"""merge_heads_and_sync_schema_mismatches

Revision ID: 99d05c58cac6
Revises: 25894688f8a2, 60cb5bb34ef1
Create Date: 2026-12-01 13:22:59.440657

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa



revision: str = '99d05c58cac6'
down_revision: Union[str, None] = ('25894688f8a2', '60cb5bb34ef1')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _col_map(inspector, table_name: str) -> dict[str, dict]:
    return {c["name"]: c for c in inspector.get_columns(table_name)}


def _index_names(inspector, table_name: str) -> set[str]:
    return {idx["name"] for idx in inspector.get_indexes(table_name)}


def _fk_by_col(inspector, table_name: str, column_name: str, referred_table: str) -> str | None:
    for fk in inspector.get_foreign_keys(table_name):
        if column_name in (fk.get("constrained_columns") or []) and fk.get("referred_table") == referred_table:
            return fk.get("name")
    return None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = set(inspector.get_table_names())

    # 1. Add missing insurances.hospital_id column, index, and FK
    if "insurances" in tables:
        ins_cols = _col_map(inspector, "insurances")
        if "hospital_id" not in ins_cols:
            op.add_column("insurances", sa.Column("hospital_id", sa.Integer(), nullable=True))

        inspector = sa.inspect(conn)
        if "ix_insurances_hospital_id" not in _index_names(inspector, "insurances"):
            op.create_index("ix_insurances_hospital_id", "insurances", ["hospital_id"], unique=False)
        if not _fk_by_col(inspector, "insurances", "hospital_id", "hospitals"):
            op.create_foreign_key(
                "fk_insurances_hospital_id",
                "insurances",
                "hospitals",
                ["hospital_id"],
                ["id"],
                ondelete="SET NULL",
            )

    # 2. Align samples.volume with Sample ORM model (String(100), nullable=True)
    if "samples" in tables:
        sample_cols = _col_map(inspector, "samples")
        vol_col = sample_cols.get("volume")
        if vol_col and "CHAR" not in str(vol_col["type"]).upper():
            op.alter_column(
                "samples",
                "volume",
                existing_type=vol_col["type"],
                type_=sa.String(length=100),
                existing_nullable=vol_col["nullable"],
                nullable=True,
            )

    # 3. Align emergency_alerts.status nullability with EmergencyAlert ORM model
    if "emergency_alerts" in tables:
        ea_cols = _col_map(inspector, "emergency_alerts")
        status_col = ea_cols.get("status")
        if status_col and status_col["nullable"]:
            conn.execute(sa.text("UPDATE emergency_alerts SET status = 'pending' WHERE status IS NULL"))
            op.alter_column(
                "emergency_alerts",
                "status",
                existing_type=sa.String(length=50),
                type_=sa.String(length=50),
                existing_nullable=True,
                nullable=False,
                server_default=sa.text("'pending'"),
            )

    # 4. Align hospital_modules columns & foreign keys with HospitalModule ORM model
    if "hospital_modules" in tables:
        hm_cols = _col_map(inspector, "hospital_modules")

        mod_code_col = hm_cols.get("module_code")
        if mod_code_col and getattr(mod_code_col["type"], "length", None) != 50:
            op.alter_column(
                "hospital_modules",
                "module_code",
                existing_type=mod_code_col["type"],
                type_=sa.String(length=50),
                existing_nullable=mod_code_col["nullable"],
                nullable=False,
            )

        hm_status_col = hm_cols.get("status")
        if hm_status_col and getattr(hm_status_col["type"], "length", None) != 20:
            op.alter_column(
                "hospital_modules",
                "status",
                existing_type=hm_status_col["type"],
                type_=sa.String(length=20),
                existing_nullable=hm_status_col["nullable"],
                nullable=False,
                server_default=sa.text("'ACTIVE'"),
            )

        activated_col = hm_cols.get("activated_at")
        if activated_col and not activated_col["nullable"]:
            op.alter_column(
                "hospital_modules",
                "activated_at",
                existing_type=sa.DateTime(),
                type_=sa.DateTime(),
                existing_nullable=False,
                nullable=True,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            )

        inspector = sa.inspect(conn)
        if "hospitals" in tables and not _fk_by_col(inspector, "hospital_modules", "hospital_id", "hospitals"):
            orphan_hospitals = conn.execute(
                sa.text(
                    "SELECT COUNT(*) FROM hospital_modules hm "
                    "LEFT JOIN hospitals h ON hm.hospital_id = h.id WHERE h.id IS NULL"
                )
            ).scalar()
            if orphan_hospitals == 0:
                op.create_foreign_key(
                    "fk_hospital_modules_hospital_id",
                    "hospital_modules",
                    "hospitals",
                    ["hospital_id"],
                    ["id"],
                    ondelete="CASCADE",
                )

        if "modules" in tables and not _fk_by_col(inspector, "hospital_modules", "module_code", "modules"):
            orphan_modules = conn.execute(
                sa.text(
                    "SELECT COUNT(*) FROM hospital_modules hm "
                    "LEFT JOIN modules m ON hm.module_code = m.code WHERE m.code IS NULL"
                )
            ).scalar()
            if orphan_modules == 0:
                op.create_foreign_key(
                    "fk_hospital_modules_module_code",
                    "hospital_modules",
                    "modules",
                    ["module_code"],
                    ["code"],
                    ondelete="CASCADE",
                )


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = set(inspector.get_table_names())

    if "hospital_modules" in tables:
        fk_mod = _fk_by_col(inspector, "hospital_modules", "module_code", "modules")
        if fk_mod:
            op.drop_constraint(fk_mod, "hospital_modules", type_="foreignkey")
        fk_hosp = _fk_by_col(inspector, "hospital_modules", "hospital_id", "hospitals")
        if fk_hosp:
            op.drop_constraint(fk_hosp, "hospital_modules", type_="foreignkey")

        hm_cols = _col_map(inspector, "hospital_modules")
        if "activated_at" in hm_cols and hm_cols["activated_at"]["nullable"]:
            conn.execute(sa.text("UPDATE hospital_modules SET activated_at = CURRENT_TIMESTAMP WHERE activated_at IS NULL"))
            op.alter_column(
                "hospital_modules",
                "activated_at",
                existing_type=sa.DateTime(),
                type_=sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            )
        if "status" in hm_cols and getattr(hm_cols["status"]["type"], "length", None) == 20:
            op.alter_column(
                "hospital_modules",
                "status",
                existing_type=sa.String(length=20),
                type_=sa.String(length=50),
                nullable=False,
                server_default=sa.text("'active'"),
            )
        if "module_code" in hm_cols and getattr(hm_cols["module_code"]["type"], "length", None) == 50:
            op.alter_column(
                "hospital_modules",
                "module_code",
                existing_type=sa.String(length=50),
                type_=sa.String(length=100),
                nullable=False,
            )

    if "emergency_alerts" in tables:
        ea_cols = _col_map(inspector, "emergency_alerts")
        if "status" in ea_cols and not ea_cols["status"]["nullable"]:
            op.alter_column(
                "emergency_alerts",
                "status",
                existing_type=sa.String(length=50),
                type_=sa.String(length=50),
                nullable=True,
                server_default=sa.text("'pending'"),
            )

    if "samples" in tables:
        sample_cols = _col_map(inspector, "samples")
        vol_col = sample_cols.get("volume")
        if vol_col and "CHAR" in str(vol_col["type"]).upper():
            op.alter_column(
                "samples",
                "volume",
                existing_type=vol_col["type"],
                type_=sa.Float(),
                existing_nullable=vol_col["nullable"],
                nullable=True,
            )

    if "insurances" in tables:
        fk_ins = _fk_by_col(inspector, "insurances", "hospital_id", "hospitals")
        if fk_ins:
            op.drop_constraint(fk_ins, "insurances", type_="foreignkey")
        if "ix_insurances_hospital_id" in _index_names(inspector, "insurances"):
            op.drop_index("ix_insurances_hospital_id", table_name="insurances")
        if "hospital_id" in _col_map(inspector, "insurances"):
            op.drop_column("insurances", "hospital_id")
