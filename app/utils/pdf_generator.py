from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from app.core.config import settings
from app.core.logger import logger

env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)


def _ensure_output_dir(subdir: str) -> Path:
    path = Path(settings.UPLOAD_DIR) / subdir
    path.mkdir(parents=True, exist_ok=True)
    return path


from fastapi.concurrency import run_in_threadpool
def html_to_pdf(html_content: str) -> bytes:
    import threading
    import asyncio
    from pathlib import Path
    from playwright.async_api import async_playwright

    pdf_bytes = None
    exc = None

    def worker():
        nonlocal pdf_bytes, exc
        import sys
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        async def _async_pdf():
            font_dir = Path(__file__).resolve().parent.parent / "static" / "fonts"
            
            dejavu_path = (font_dir / "DejaVuSans.ttf").as_posix()
            noto_path = (font_dir / "NotoSansDevanagari-Regular.ttf").as_posix()
            
            dejavu_url = f"file://{dejavu_path}" if dejavu_path.startswith("/") else f"file:///{dejavu_path}"
            noto_url = f"file://{noto_path}" if noto_path.startswith("/") else f"file:///{noto_path}"

            font_css = f'''
            <style>
            @font-face {{
                font-family: 'DejaVuSans';
                src: url('{dejavu_url}') format('truetype');
            }}
            @font-face {{
                font-family: 'NotoSansDevanagari';
                src: url('{noto_url}') format('truetype');
            }}
            </style>
            '''
            
            processed_html = html_content
            if '</head>' in processed_html:
                processed_html = processed_html.replace('</head>', font_css + '</head>')
            else:
                processed_html = font_css + processed_html

            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--no-zygote",
                        "--allow-file-access-from-files",
                    ]
                )
                try:
                    page = await browser.new_page()
                    await page.set_content(processed_html, wait_until='load', timeout=30000)
                    
                    pdf_data = await page.pdf(
                        prefer_css_page_size=True,
                        print_background=True
                    )
                    
                    return pdf_data
                finally:
                    await browser.close()

        try:
            pdf_bytes = asyncio.run(_async_pdf())
        except Exception as e:
            exc = e

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout=30)

    if t.is_alive():
        logger.warning("Playwright PDF generation timed out after 30s. Falling back to xhtml2pdf.")
        exc = TimeoutError("Playwright PDF generation timed out")

    if not exc and pdf_bytes and pdf_bytes.startswith(b"%PDF-"):
        return pdf_bytes

    if not exc and pdf_bytes:
        logger.warning("Playwright returned invalid PDF bytes (missing %%PDF- header). Falling back to xhtml2pdf.")
        exc = ValueError("Playwright returned non-PDF output")

    if exc or not pdf_bytes:
        logger.warning("Playwright PDF generation failed: %s. Falling back to xhtml2pdf.", exc)
        try:
            import io
            import re
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from xhtml2pdf import default as xhtml_default
            from xhtml2pdf import pisa

            font_dir = Path(__file__).resolve().parent.parent / "static" / "fonts"
            registered = set(pdfmetrics.getRegisteredFontNames())
            for font_name, filename in (
                ("DejaVuSans", "DejaVuSans.ttf"),
                ("NotoSansDevanagari", "NotoSansDevanagari-Regular.ttf"),
            ):
                font_file = font_dir / filename
                if font_file.is_file():
                    if font_name not in registered:
                        pdfmetrics.registerFont(TTFont(font_name, str(font_file)))
                        registered.add(font_name)
                    xhtml_default.DEFAULT_FONT[font_name.lower()] = font_name

            # xhtml2pdf crashes with TypeError on CSS3 @page margin-box at-rules (e.g. @bottom-right)
            pisa_html = re.sub(
                r"@(?:top|bottom)-(?:left|center|right)(?:-corner)?\s*\{[^}]*\}",
                "",
                html_content,
            )
            result = io.BytesIO()
            pdf = pisa.pisaDocument(io.StringIO(pisa_html), result)
            pisa_bytes = result.getvalue()
            if not pdf.err and pisa_bytes.startswith(b"%PDF-"):
                logger.info("xhtml2pdf successfully generated PDF fallback.")
                return pisa_bytes
            logger.error("xhtml2pdf failed with err=%s, len=%s", pdf.err, len(pisa_bytes))
        except Exception as pisa_exc:
            logger.error("xhtml2pdf fallback exception: %s", pisa_exc)
        raise Exception(f"PDF generation failed: {exc}") from exc

    return pdf_bytes


def resolve_logo_as_data_uri(logo_path: str | None, fallback: bool = False) -> str | None:
    """
    Converts a local image path or existing data URI to a Base64 Data URI.
    Supports PNG, JPG, and JPEG files.
    Verifies that the file exists before reading.
    Returns None if logo_path is missing, invalid, or file does not exist (unless fallback=True).
    """
    import base64
    import mimetypes
    import os

    resolved = None

    if logo_path and isinstance(logo_path, str):
        stripped_path = logo_path.strip()
        if stripped_path and stripped_path.lower() not in ("string", "none", "null", "undefined", "false"):
            if stripped_path.startswith("data:"):
                return stripped_path

            norm_path = stripped_path.lstrip("/\\")
            candidates = [
                stripped_path,
                norm_path,
                os.path.join("app", norm_path),
                os.path.abspath(stripped_path),
                os.path.abspath(norm_path),
                os.path.abspath(os.path.join("app", norm_path)),
            ]
            for c in candidates:
                if os.path.exists(c) and os.path.isfile(c):
                    resolved = c
                    break

    if not resolved and fallback:
        for fb in ["app/static/images/logo.png", "app/static/logo.png"]:
            if os.path.exists(fb) and os.path.isfile(fb):
                resolved = os.path.abspath(fb)
                break

    if not resolved:
        return None

    mime_type, _ = mimetypes.guess_type(resolved)
    if not mime_type:
        ext = os.path.splitext(resolved)[1].lower()
        if ext in (".jpg", ".jpeg"):
            mime_type = "image/jpeg"
        elif ext == ".png":
            mime_type = "image/png"
        else:
            mime_type = "image/png"

    try:
        with open(resolved, "rb") as f:
            b64_data = base64.b64encode(f.read()).decode("utf-8")
        return f"data:{mime_type};base64,{b64_data}"
    except Exception as exc:
        logger.warning("Failed to encode hospital logo from %s: %s", resolved, exc)
        return None


def _coerce_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _build_qr_matrix_modules(payload: str) -> list[tuple[int, int]]:
    """Build deterministic 21x21 QR data-module coordinates seeded from real patient/invoice text."""
    import hashlib

    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    modules: list[tuple[int, int]] = []
    bit_idx = 0
    for y in range(21):
        for x in range(21):
            in_tl = x <= 7 and y <= 7
            in_tr = x >= 13 and y <= 7
            in_bl = x <= 7 and y >= 13
            in_timing = x == 6 or y == 6
            if in_tl or in_tr or in_bl or in_timing:
                continue
            byte_val = digest[(bit_idx // 8) % len(digest)]
            if (byte_val >> (bit_idx % 8)) & 1:
                modules.append((x, y))
            bit_idx += 1
    return modules


def _prepare_invoice_render_data(data: dict) -> dict:
    render_data = dict(data)
    # invoice_number is always passed explicitly as the first arg to generate_invoice_pdf/html
    # so remove it from render_data to prevent "multiple values for keyword argument" TypeError
    render_data.pop("invoice_number", None)

    # --- Alias mappings: tests (and some callers) may pass keys with _header_ or _data_uri_ suffixes.
    # Map them to the canonical template keys without overwriting existing values.
    _alias_once = [
        ("hospital_logo_data_uri", "logo_data_uri"),
        ("doctor_header_name",     "doctor_name"),
        ("doctor_header_role",     "doctor_designation"),
        ("doctor_header_qual",     "doctor_qualification"),
        ("doctor_header_reg",      "doctor_license_number"),
        ("patient_uhid",           "patient_code"),
        ("patient_header_age",     "patient_age"),
        ("patient_header_gender",  "patient_gender"),
        ("patient_header_address", "patient_full_address"),
        ("consultation_datetime_str", "consultation_datetime"),
    ]
    for src, dst in _alias_once:
        if render_data.get(src) and not render_data.get(dst):
            render_data[dst] = render_data[src]

    logo_uri = resolve_logo_as_data_uri(
        render_data.get("logo_data_uri") or render_data.get("hospital_logo")
    )
    render_data["hospital_logo"] = logo_uri
    render_data["logo_data_uri"] = logo_uri
    render_data["logo_base64"] = (
        logo_uri.split(",", 1)[1] if (logo_uri and "," in logo_uri) else None
    )

    is_nabh = _coerce_bool_flag(render_data.get("is_nabh_accredited", False))
    acc_uri: str | None = None
    if is_nabh:
        raw_acc = (
            render_data.get("accreditation_logo_data_uri")
            or render_data.get("accreditation_logo_path")
        )
        if not raw_acc and render_data.get("accreditation_logo_base64"):
            raw_b64 = str(render_data.get("accreditation_logo_base64")).strip()
            if raw_b64 and raw_b64.lower() not in ("string", "none", "null", "undefined", "false"):
                raw_acc = raw_b64 if raw_b64.startswith("data:") else f"data:image/png;base64,{raw_b64}"
        acc_uri = resolve_logo_as_data_uri(raw_acc)

    render_data["is_nabh_accredited"] = is_nabh
    render_data["accreditation_logo_data_uri"] = acc_uri
    render_data["accreditation_logo_base64"] = (
        acc_uri.split(",", 1)[1] if (acc_uri and "," in acc_uri) else None
    )

    # Derive fallback header identity/QR only from actual non-placeholder values if not already resolved
    if not render_data.get("patient_header_name"):
        pname = str(render_data.get("patient_name") or "").strip()
        if pname and pname.lower() not in ("walk-in patient", "anonymous patient", "-", "none", "null"):
            render_data["patient_header_name"] = pname.upper()
    if not render_data.get("patient_mobile"):
        pphone = str(render_data.get("patient_phone") or "").strip()
        if pphone and pphone.lower() not in ("-", "--", "n/a", "none", "null"):
            render_data["patient_mobile"] = pphone

    qr_payload = render_data.get("qr_payload")
    if not qr_payload:
        qr_parts = [
            f"UHID:{render_data['patient_code']}" if render_data.get("patient_code") else "",
            f"PAT:{render_data['patient_header_name']}" if render_data.get("patient_header_name") else "",
        ]
        qr_payload = "|".join(p for p in qr_parts if p) or None
    render_data["qr_payload"] = qr_payload
    if qr_payload and "qr_modules" not in render_data:
        render_data["qr_modules"] = _build_qr_matrix_modules(str(qr_payload))

    return render_data


async def generate_invoice_html(bill_number: str, data: dict) -> str:
    template = env.get_template("invoice_template.html")
    render_data = _prepare_invoice_render_data(data)
    html = template.render(invoice_number=bill_number, **render_data)
    output_dir = _ensure_output_dir("invoices")
    file_path = output_dir / f"{bill_number}.html"
    file_path.write_text(html, encoding="utf-8")
    logger.info("Invoice generated: %s", file_path)
    return str(file_path)


async def generate_invoice_pdf(bill_number: str, data: dict) -> tuple[str, bytes]:
    template = env.get_template("invoice_template.html")
    render_data = _prepare_invoice_render_data(data)
    html = template.render(invoice_number=bill_number, **render_data)
    pdf_bytes = await run_in_threadpool(html_to_pdf, html)
    output_dir = _ensure_output_dir("invoices")
    file_path = output_dir / f"{bill_number}.pdf"
    file_path.write_bytes(pdf_bytes)
    logger.info("Invoice PDF generated: %s", file_path)
    return str(file_path), pdf_bytes


def format_cell_value(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        items = []
        for item in val:
            if isinstance(item, dict):
                if "label" in item and "value" in item:
                    items.append(f"{item['label']}: {item['value']}")
                else:
                    items.append(str(item))
            elif hasattr(item, "label") and hasattr(item, "value"):
                items.append(f"{getattr(item, 'label')}: {getattr(item, 'value')}")
            else:
                items.append(str(item))
        return ", ".join(items)
    if isinstance(val, dict):
        if "label" in val and "value" in val:
            return f"{val['label']}: {val['value']}"
        return ", ".join(f"{k}: {v}" for k, v in val.items())
    return str(val)


async def generate_lab_report_html(report_number: str, data: dict, *, file_suffix: str = "") -> str:
    template = env.get_template("report_template.html")
    report_type = data.get("title", "Diagnostic Report")
    
    # Process hospital logo if local file path
    data["hospital_logo"] = resolve_logo_as_data_uri(data.get("hospital_logo"))

    # Process rows/columns to handle lists of dicts (like model_dump from responses)
    rows = data.get("rows", [])
    columns = data.get("columns", [])
    formatted_rows = []
    
    if rows and isinstance(rows[0], dict):
        keys = list(rows[0].keys())
        columns = [k.replace("_", " ").title() for k in keys]
        for r in rows:
            formatted_rows.append([format_cell_value(r.get(k)) for k in keys])
        data["columns"] = columns
        data["rows"] = formatted_rows
    else:
        for r in rows:
            if isinstance(r, (list, tuple)):
                formatted_rows.append([format_cell_value(cell) for cell in r])
            else:
                formatted_rows.append([format_cell_value(r)])
        data["rows"] = formatted_rows

    render_context = dict(data)
    render_context["report_number"] = report_number
    render_context["report_type"] = report_type
    html = template.render(**render_context)

    # Save folder based on report type
    folder_name = "lab_reports"
    output_dir = _ensure_output_dir(folder_name)

    # Generate a real PDF and strictly validate %PDF- signature (never save HTML as PDF)
    try:
        pdf_bytes = await run_in_threadpool(html_to_pdf, html)
    except Exception as exc:
        logger.error("Lab report PDF conversion failed for %s: %s", report_number, exc)
        raise

    if not isinstance(pdf_bytes, (bytes, bytearray)) or not bytes(pdf_bytes).startswith(b"%PDF-"):
        logger.error("Lab report PDF conversion returned non-PDF bytes for %s", report_number)
        raise ValueError(f"Generated lab report for {report_number} is not a valid PDF")

    file_path = output_dir / f"{report_number}{file_suffix}.pdf"
    file_path.write_bytes(bytes(pdf_bytes))
    logger.info("Report PDF generated: %s", file_path)

    # Return web-relative path with forward slashes (strip leading 'app' prefix)
    relative = str(file_path).replace("\\", "/")
    if relative.startswith("app/"):
        relative = relative[len("app"):]
    return relative


async def generate_analytics_report_html(report_number: str, data: dict) -> str:
    template = env.get_template("analytics_export_template.html")
    report_title = data.get("title", "Analytics Report")
    report_type = data.get("report_type", "analytics")

    # Process hospital logo if local file path
    data["hospital_logo"] = resolve_logo_as_data_uri(data.get("hospital_logo"))

    raw_rows = data.get("rows", [])
    summary_cards = []
    tables = []
    generic_columns = []
    generic_rows = []

    if raw_rows and isinstance(raw_rows[0], dict):
        first_dict = raw_rows[0]
        has_analytics_structure = any(isinstance(v, list) for v in first_dict.values())
        if has_analytics_structure or len(raw_rows) == 1:
            for k, v in first_dict.items():
                title_k = k.replace("_", " ").title()
                if isinstance(v, (int, float, str)) or v is None:
                    if isinstance(v, float):
                        if "revenue" in k.lower() or "amount" in k.lower():
                            val_str = f"₹ {v:,.2f}"
                        else:
                            val_str = f"{v:,.2f}".rstrip("0").rstrip(".") if "." in f"{v:,.2f}" else f"{v:,.2f}"
                    elif isinstance(v, int):
                        val_str = f"{v:,}"
                    else:
                        val_str = str(v) if v is not None else "-"
                    summary_cards.append({"label": title_k, "value": val_str})

                elif isinstance(v, list) and v:
                    if isinstance(v[0], dict):
                        if "label" in v[0] and "value" in v[0]:
                            col1_name = "Metric / Category"
                            k_lower = k.lower()
                            if "gender" in k_lower:
                                col1_name = "Gender"
                            elif "trend" in k_lower or "daily" in k_lower or "date" in k_lower:
                                col1_name = "Date / Period"
                            elif "payment" in k_lower or "method" in k_lower:
                                col1_name = "Payment Method"
                            elif "department" in k_lower:
                                col1_name = "Department"
                            elif "status" in k_lower:
                                col1_name = "Status"
                            elif "availability" in k_lower:
                                col1_name = "Availability"

                            col2_name = "Amount" if ("revenue" in k_lower or "amount" in k_lower) else "Count / Total"

                            tbl_rows = []
                            for item in v:
                                lbl = str(item.get("label") or "-")
                                val = item.get("value")
                                if isinstance(val, float) and ("revenue" in k_lower or "amount" in k_lower):
                                    v_str = f"₹ {val:,.2f}"
                                elif isinstance(val, (int, float)):
                                    v_str = f"{val:,.0f}" if float(val).is_integer() else f"{val:,.2f}"
                                else:
                                    v_str = str(val or "-")
                                tbl_rows.append([lbl, v_str])

                            tables.append({
                                "title": title_k,
                                "columns": [col1_name, col2_name],
                                "rows": tbl_rows
                            })
                        elif "name" in v[0] and "data" in v[0]:
                            for series in v:
                                s_name = series.get("name") or title_k
                                s_data = series.get("data") or []
                                s_rows = []
                                for dp in s_data:
                                    if isinstance(dp, dict):
                                        s_rows.append([str(dp.get("label", "-")), str(dp.get("value", "-"))])
                                if s_rows:
                                    tables.append({
                                        "title": s_name,
                                        "columns": ["Period / Label", "Value"],
                                        "rows": s_rows
                                    })
                        else:
                            cols = [ck.replace("_", " ").title() for ck in v[0].keys()]
                            tbl_rows = []
                            for item in v:
                                tbl_rows.append([format_cell_value(item.get(ck)) for ck in v[0].keys()])
                            tables.append({
                                "title": title_k,
                                "columns": cols,
                                "rows": tbl_rows
                            })
        else:
            keys = list(first_dict.keys())
            generic_columns = [k.replace("_", " ").title() for k in keys]
            for r in raw_rows:
                generic_rows.append([format_cell_value(r.get(k)) for k in keys])
    elif raw_rows:
        for r in raw_rows:
            if isinstance(r, (list, tuple)):
                generic_rows.append([format_cell_value(cell) for cell in r])
            else:
                generic_rows.append([format_cell_value(r)])

    render_context = dict(data)
    render_context["report_number"] = report_number
    render_context["report_type"] = report_type
    render_context["report_title"] = report_title
    render_context["summary_cards"] = summary_cards
    render_context["tables"] = tables
    render_context["generic_columns"] = generic_columns
    render_context["generic_rows"] = generic_rows

    html = template.render(**render_context)

    folder_name = "analytics_reports"
    output_dir = _ensure_output_dir(folder_name)

    try:
        pdf_bytes = await run_in_threadpool(html_to_pdf, html)
        file_path = output_dir / f"{report_number}.pdf"
        file_path.write_bytes(pdf_bytes)
        logger.info("Analytics Report PDF generated: %s", file_path)
    except Exception as exc:
        logger.warning("PDF conversion failed (%s), falling back to HTML", exc)
        file_path = output_dir / f"{report_number}.html"
        file_path.write_text(html, encoding="utf-8")
        logger.info("Analytics Report HTML generated: %s", file_path)

    relative = str(file_path).replace("\\", "/")
    if relative.startswith("app/"):
        relative = relative[len("app"):]
    return relative
