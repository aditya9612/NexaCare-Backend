import pytest
from jinja2 import Environment, FileSystemLoader
from app.utils.pdf_generator import generate_invoice_pdf

env = Environment(loader=FileSystemLoader("app/templates"))

def test_invoice_template_renders_hospital_name():
    template = env.get_template("invoice_template.html")
    html = template.render(
        hospital_name="City Care Super Speciality Hospital",
        invoice_number="BIL-2026100567AC1B",
        patient_name="Yogesh Rahane",
        patient_phone="+917898789846",
        patient_email="yogesh@user.com",
        date="2026-10-05",
        status="Pending",
        items=[],
        subtotal="0.00",
        discount_percent="0.0",
        discount_amount="0.00",
        gst_rate="18.0",
        gst_amount="0.00",
        tax_amount="0.00",
        total_amount="0.00",
        paid_amount="0.00",
        balance_amount="0.00",
        notes="Test Notes",
    )
    
    # Assert hospital name replaces hardcoded INVOICE
    assert "City Care Super Speciality Hospital" in html
    assert '<div class="invoice-title">INVOICE</div>' not in html
    
    # Assert compact consolidated header is used (no redundant Patient Details / Invoice Information cards)
    assert 'width: 35%' not in html
    assert 'width: 45%' not in html
    assert '<div class="section-title">Patient Details</div>' not in html
    assert '<div class="section-title">Invoice Information</div>' not in html
    assert "BIL-2026100567AC1B" in html
    assert "2026-10-05" in html
    assert "Pending" in html


def test_invoice_template_fallback_hospital_name():
    template = env.get_template("invoice_template.html")
    html = template.render(
        hospital_name=None,
        invoice_number="BIL-TEST-001",
        patient_name="John Doe",
        patient_phone="-",
        patient_email="-",
        date="2026-10-05",
        status="Paid",
        items=[],
        subtotal="0.00",
        discount_percent="0.0",
        discount_amount="0.00",
        gst_rate="0.0",
        gst_amount="0.00",
        tax_amount="0.00",
        total_amount="0.00",
        paid_amount="0.00",
        balance_amount="0.00",
        notes="",
    )
    assert "Hospital" in html
    assert "NexaCare Hospital" not in html
    assert '<div class="invoice-title">INVOICE</div>' not in html


@pytest.mark.asyncio
async def test_generate_invoice_pdf_success():
    data = {
        "hospital_name": "City Care Super Speciality Hospital",
        "patient_name": "Yogesh Rahane",
        "patient_phone": "+917898789846",
        "patient_email": "yogesh@user.com",
        "date": "2026-10-05",
        "items": [],
        "subtotal": "100.00",
        "discount_percent": "0.0",
        "discount_amount": "0.00",
        "gst_rate": "18.0",
        "gst_amount": "18.00",
        "tax_amount": "18.00",
        "total_amount": "118.00",
        "paid_amount": "118.00",
        "balance_amount": "0.00",
        "status": "Paid",
        "notes": "Thank you",
    }
    file_path, pdf_bytes = await generate_invoice_pdf("BIL-TEST-PDF", data)
    assert len(pdf_bytes) > 0
    assert pdf_bytes.startswith(b"%PDF")


def test_invoice_template_monochrome_table_and_totals():
    template = env.get_template("invoice_template.html")
    html = template.render(
        hospital_name="NexaCare Default Hospital",
        invoice_number="BIL-MONO-001",
        patient_name="Rahul Patil",
        patient_phone="+919922202080",
        patient_email="rahul@example.com",
        date="2026-11-30",
        status="Paid",
        items=[{"description": "Consultation", "quantity": 1, "unit_price": "500.00", "line_total": "500.00"}],
        subtotal="500.00",
        discount_percent="0.0",
        discount_amount="0.00",
        gst_rate="0.0",
        gst_amount="0.00",
        tax_amount="0.00",
        total_amount="500.00",
        paid_amount="500.00",
        balance_amount="0.00",
        notes="",
    )
    # Monochrome Billed Items header (white bg, black text, black border, bold)
    assert "background-color: #ffffff;\n      color: #000000;\n      font-weight: 800;" in html or (
        "background-color: #ffffff;" in html and "border: 1px solid #000000;" in html
    )
    assert "#2563eb" not in html.split(".th-header {")[1].split("}")[0]
    assert "#2563eb" not in html.split(".grand-total-label {")[1].split("}")[0]
    assert "#2563eb" not in html.split(".grand-total-value {")[1].split("}")[0]
    assert "#f1f5f9" not in html
    assert "color: #16a34a;" not in html.split("<!-- Summary Section -->")[1]
    assert "color: #dc2626;" not in html.split("<!-- Summary Section -->")[1]
    assert "<strong>Grand Total:</strong>" in html
    assert "<strong>Rs. 500.00</strong>" in html
    # 3-column Billed Items table: Qty and Unit Price removed
    thead_html = html.split("<thead>")[1].split("</thead>")[0]
    assert "<strong>Sr. No.</strong>" in thead_html
    assert "<strong>Description</strong>" in thead_html
    assert "<strong>Total (Rs.)</strong>" in thead_html
    assert "Qty" not in thead_html
    assert "Unit Price" not in thead_html
    assert "Consultation" in html
    assert "500.00" in html
