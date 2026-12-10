import csv
import uuid
from pathlib import Path
from typing import Any, Dict, List

from app.core.config import settings
from app.core.logger import logger


def generate_excel_report(report_type: str, rows: List[Dict[str, Any]]) -> str:
    """Generate CSV-based Excel-compatible export (no extra dependency)."""
    output_dir = Path(settings.UPLOAD_DIR) / "exports"
    output_dir.mkdir(parents=True, exist_ok=True)
    file_path = output_dir / f"{report_type}_{uuid.uuid4().hex[:8]}.csv"

    if not rows:
        rows = [{"message": "No data available"}]

    from app.utils.csv_security import sanitize_csv_dict
    from app.utils.helpers import format_datetime_ist_12h, utc_now

    fieldnames = list(rows[0].keys())
    with open(file_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        sanitized_rows = [sanitize_csv_dict(r) for r in rows]
        writer.writerows(sanitized_rows)
        raw_writer = csv.writer(f)
        raw_writer.writerow([])
        raw_writer.writerow(["Generated At", format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)])

    logger.info("Excel/CSV report generated: %s", file_path)
    # Return web-relative path with forward slashes (strip leading 'app' prefix)
    relative = str(file_path).replace("\\", "/")
    if relative.startswith("app/"):
        relative = relative[len("app"):]
    return relative
