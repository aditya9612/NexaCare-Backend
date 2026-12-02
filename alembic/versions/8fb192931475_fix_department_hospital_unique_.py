"""fix_department_hospital_unique_constraints

Revision ID: 8fb192931475
Revises: 60cb5bb34ef1
Create Date: 2026-12-01 18:12:53.630052

"""
from typing import Sequence, Union
import logging

from alembic import op
import sqlalchemy as sa


revision: str = '8fb192931475'
down_revision: Union[str, None] = '60cb5bb34ef1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")


def _get_unique_targets(inspector: sa.Inspector, table_name: str) -> tuple[list[tuple[str, str, tuple[str, ...]]], list[tuple[str, tuple[str, ...]]]]:
    """
    Inspect unique indexes and unique constraints on `table_name`.
    Returns:
      - unique_items: list of (kind ['constraint' | 'index'], name, tuple(column_names))
      - all_indexes: list of (name, tuple(column_names))
    """
    unique_items: list[tuple[str, str, tuple[str, ...]]] = []
    seen_names: set[str] = set()

    for uc in inspector.get_unique_constraints(table_name):
        name = uc.get("name")
        cols = tuple(uc.get("column_names") or ())
        if name and cols and name.upper() != "PRIMARY":
            unique_items.append(("constraint", name, cols))
            seen_names.add(name)

    all_indexes: list[tuple[str, tuple[str, ...]]] = []
    for idx in inspector.get_indexes(table_name):
        name = idx.get("name")
        cols = tuple(idx.get("column_names") or ())
        if name and cols:
            all_indexes.append((name, cols))
            if idx.get("unique") and name not in seen_names and name.upper() != "PRIMARY":
                unique_items.append(("index", name, cols))
                seen_names.add(name)

    return unique_items, all_indexes


def _drop_unique_entry(bind: sa.engine.Connection, table_name: str, kind: str, name: str) -> None:
    if bind.dialect.name == "mysql":
        # MySQL drops both UNIQUE KEY constraints and UNIQUE INDEX via DROP INDEX
        op.drop_index(name, table_name=table_name)
    elif kind == "constraint":
        op.drop_constraint(name, table_name=table_name, type_="unique")
    else:
        op.drop_index(name, table_name=table_name)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "departments" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("departments")}
    name_col = "department_name" if "department_name" in columns else ("name" if "name" in columns else None)
    code_col = "department_code" if "department_code" in columns else None

    if not name_col:
        raise RuntimeError("Migration aborted: 'departments' table has neither 'department_name' nor 'name' column.")

    # Ensure hospital_id exists before running pre-flight checks if missing on an older schema
    if "hospital_id" not in columns:
        op.add_column("departments", sa.Column("hospital_id", sa.Integer(), nullable=True))
        op.create_index("ix_departments_hospital_id", "departments", ["hospital_id"], unique=False)
        if "hospitals" in inspector.get_table_names():
            op.create_foreign_key(
                "fk_departments_hospital_id_hospitals",
                "departments",
                "hospitals",
                ["hospital_id"],
                ["id"],
                ondelete="SET NULL",
            )
        inspector = sa.inspect(bind)

    # 1. Pre-flight data validation BEFORE executing constraint DDL (MySQL DDL commits implicitly)
    null_hosp_count = bind.execute(sa.text("SELECT COUNT(*) FROM departments WHERE hospital_id IS NULL")).scalar() or 0
    if null_hosp_count > 0:
        logger.warning(
            "Found %d department row(s) with NULL hospital_id. Checking for conflicting NULL-tenant duplicates.",
            null_hosp_count,
        )
        null_dups = bind.execute(
            sa.text(
                f"SELECT LOWER({name_col}) AS norm_name, COUNT(*) AS cnt "
                f"FROM departments WHERE hospital_id IS NULL "
                f"GROUP BY LOWER({name_col}) HAVING COUNT(*) > 1"
            )
        ).fetchall()
        if null_dups:
            raise RuntimeError(
                f"Migration aborted: {null_hosp_count} department row(s) have NULL hospital_id with duplicate names: {null_dups}. "
                "Assign valid hospital_id values or resolve duplicates manually before migrating."
            )

    dup_names = bind.execute(
        sa.text(
            f"SELECT hospital_id, LOWER({name_col}) AS norm_name, COUNT(*) AS cnt "
            f"FROM departments "
            f"GROUP BY hospital_id, LOWER({name_col}) HAVING COUNT(*) > 1"
        )
    ).fetchall()
    if dup_names:
        raise RuntimeError(
            f"Migration aborted: duplicate department names detected within the same hospital_id: {dup_names}. "
            "Resolve intra-hospital duplicates manually before applying composite unique constraint."
        )

    if code_col:
        dup_codes = bind.execute(
            sa.text(
                f"SELECT hospital_id, LOWER({code_col}) AS norm_code, COUNT(*) AS cnt "
                f"FROM departments WHERE {code_col} IS NOT NULL "
                f"GROUP BY hospital_id, LOWER({code_col}) HAVING COUNT(*) > 1"
            )
        ).fetchall()
        if dup_codes:
            raise RuntimeError(
                f"Migration aborted: duplicate department codes detected within the same hospital_id: {dup_codes}. "
                "Resolve intra-hospital duplicate codes manually before applying composite unique constraint."
            )

    # 2. Add composite UNIQUE constraints FIRST (so uniqueness is never dropped on partial failure)
    unique_items, all_indexes = _get_unique_targets(inspector, "departments")
    has_comp_name = any(set(cols) == {"hospital_id", name_col} for _, _, cols in unique_items)
    if not has_comp_name:
        op.create_unique_constraint("uq_department_hospital_name", "departments", ["hospital_id", name_col])

    if code_col:
        has_comp_code = any(set(cols) == {"hospital_id", code_col} for _, _, cols in unique_items)
        if not has_comp_code:
            op.create_unique_constraint("uq_department_hospital_code", "departments", ["hospital_id", code_col])

    # 3. Drop ONLY confirmed single-column global UNIQUE indexes/constraints on name/code
    inspector = sa.inspect(bind)
    unique_items, all_indexes = _get_unique_targets(inspector, "departments")
    dropped_global_name = False
    dropped_global_code = False

    for kind, idx_name, cols in unique_items:
        if cols in ((name_col,), ("name",)):
            _drop_unique_entry(bind, "departments", kind, idx_name)
            dropped_global_name = True
        elif code_col and cols == (code_col,):
            _drop_unique_entry(bind, "departments", kind, idx_name)
            dropped_global_code = True

    # 4. Ensure non-unique lookup indexes match Department model expectations
    if dropped_global_name or not any(cols == (name_col,) for _, cols in all_indexes):
        inspector = sa.inspect(bind)
        _, refreshed_indexes = _get_unique_targets(inspector, "departments")
        if not any(name == "ix_departments_department_name" for name, _ in refreshed_indexes):
            op.create_index("ix_departments_department_name", "departments", [name_col], unique=False)

    if code_col and (dropped_global_code or not any(cols == (code_col,) for _, cols in all_indexes)):
        inspector = sa.inspect(bind)
        _, refreshed_indexes = _get_unique_targets(inspector, "departments")
        if not any(name == "ix_departments_department_code" for name, _ in refreshed_indexes):
            op.create_index("ix_departments_department_code", "departments", [code_col], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "departments" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("departments")}
    name_col = "department_name" if "department_name" in columns else ("name" if "name" in columns else None)
    code_col = "department_code" if "department_code" in columns else None

    if not name_col:
        return

    # Safety gate: refuse downgrade if cross-hospital duplicates exist (never drop composite uniqueness unsafely)
    cross_name_dups = bind.execute(
        sa.text(
            f"SELECT LOWER({name_col}) AS norm_name, COUNT(*) AS cnt "
            f"FROM departments GROUP BY LOWER({name_col}) HAVING COUNT(*) > 1"
        )
    ).fetchall()
    if cross_name_dups:
        raise RuntimeError(
            "Downgrade aborted: cross-hospital duplicate department names exist "
            f"({cross_name_dups}); restoring global uniqueness is impossible without data loss."
        )

    if code_col:
        cross_code_dups = bind.execute(
            sa.text(
                f"SELECT LOWER({code_col}) AS norm_code, COUNT(*) AS cnt "
                f"FROM departments WHERE {code_col} IS NOT NULL "
                f"GROUP BY LOWER({code_col}) HAVING COUNT(*) > 1"
            )
        ).fetchall()
        if cross_code_dups:
            raise RuntimeError(
                "Downgrade aborted: cross-hospital duplicate department codes exist "
                f"({cross_code_dups}); restoring global uniqueness is impossible without data loss."
            )

    # Restore global unique indexes FIRST, then drop composite constraints
    unique_items, all_indexes = _get_unique_targets(inspector, "departments")
    if not any(cols == (name_col,) for _, _, cols in unique_items):
        for idx_name, cols in all_indexes:
            if cols == (name_col,) and idx_name == "ix_departments_department_name":
                op.drop_index("ix_departments_department_name", table_name="departments")
        op.create_index("ix_departments_department_name", "departments", [name_col], unique=True)

    if code_col and not any(cols == (code_col,) for _, _, cols in unique_items):
        for idx_name, cols in all_indexes:
            if cols == (code_col,) and idx_name == "ix_departments_department_code":
                op.drop_index("ix_departments_department_code", table_name="departments")
        op.create_index("ix_departments_department_code", "departments", [code_col], unique=True)

    inspector = sa.inspect(bind)
    unique_items, _ = _get_unique_targets(inspector, "departments")
    for kind, name, cols in unique_items:
        if name == "uq_department_hospital_name" or set(cols) == {"hospital_id", name_col}:
            _drop_unique_entry(bind, "departments", kind, name)
        elif code_col and (name == "uq_department_hospital_code" or set(cols) == {"hospital_id", code_col}):
            _drop_unique_entry(bind, "departments", kind, name)
