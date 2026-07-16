"""
TileSphere document PDF generators (PO + Dispatch).
Professional B2B document layout with proper Unicode currency (₹) rendering.
"""
import os
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable,
)

DOCS_DIR = Path("/app/backend/storage/docs")
DOCS_DIR.mkdir(parents=True, exist_ok=True)

# --- Register DejaVu Sans (supports ₹ + full unicode) ---
_FONT = "Helvetica"
_FONT_BOLD = "Helvetica-Bold"
try:
    _DEJAVU = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    _DEJAVU_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    if os.path.exists(_DEJAVU):
        pdfmetrics.registerFont(TTFont("DejaVu", _DEJAVU))
        pdfmetrics.registerFont(TTFont("DejaVu-Bold", _DEJAVU_BOLD))
        _FONT = "DejaVu"
        _FONT_BOLD = "DejaVu-Bold"
except Exception:
    pass

INK = colors.HexColor("#111119")
INK_SOFT = colors.HexColor("#3d3d4a")
BORDER = colors.HexColor("#1f1f28")
STRIPE = colors.HexColor("#f3f3f6")
MUTED = colors.HexColor("#6c6c7a")
ACCENT = colors.HexColor("#0f5132")  # deep green for GST / accounting docs

R = "\u20B9"  # ₹


def _fmt(n) -> str:
    """Indian-style comma-grouping with rupee symbol."""
    try:
        n = float(n)
    except Exception:
        return f"{R} 0.00"
    neg = n < 0
    n = abs(n)
    i, d = f"{n:.2f}".split(".")
    if len(i) > 3:
        head, tail = i[:-3], i[-3:]
        head = ",".join([head[max(0, x - 2):x] for x in range(len(head), 0, -2)][::-1])
        i = f"{head},{tail}"
    return f"{'-' if neg else ''}{R} {i}.{d}"


def _rupees_in_words(n: float) -> str:
    n = int(round(n))
    if n == 0:
        return "Zero Rupees Only"
    ones = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
            "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
            "Seventeen", "Eighteen", "Nineteen"]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]

    def under_hundred(k):
        if k < 20:
            return ones[k]
        return tens[k // 10] + (" " + ones[k % 10] if k % 10 else "")

    def under_thousand(k):
        h = k // 100
        r = k % 100
        s = ""
        if h:
            s += ones[h] + " Hundred"
            if r:
                s += " and "
        if r:
            s += under_hundred(r)
        return s

    parts = []
    crore = n // 10000000
    n %= 10000000
    lakh = n // 100000
    n %= 100000
    thou = n // 1000
    n %= 1000
    rest = n
    if crore:
        parts.append(under_thousand(crore) + " Crore")
    if lakh:
        parts.append(under_thousand(lakh) + " Lakh")
    if thou:
        parts.append(under_thousand(thou) + " Thousand")
    if rest:
        parts.append(under_thousand(rest))
    return " ".join(parts).strip() + " Rupees Only"


def _styles():
    base = getSampleStyleSheet()
    return {
        "wm": ParagraphStyle("wm", parent=base["Heading1"], fontName=_FONT_BOLD,
                             fontSize=22, leading=26, textColor=INK, spaceAfter=2),
        "doc_title": ParagraphStyle("doc_title", parent=base["Heading1"], fontName=_FONT_BOLD,
                                    fontSize=16, leading=19, textColor=colors.white, alignment=1),
        "meta_label": ParagraphStyle("meta_label", parent=base["BodyText"], fontName=_FONT_BOLD,
                                     fontSize=7.5, leading=10, textColor=MUTED),
        "meta_value": ParagraphStyle("meta_value", parent=base["BodyText"], fontName=_FONT_BOLD,
                                     fontSize=9.5, leading=12, textColor=INK),
        "small": ParagraphStyle("small", parent=base["BodyText"], fontName=_FONT, fontSize=7.5, textColor=MUTED, leading=10),
        "body": ParagraphStyle("body", parent=base["BodyText"], fontName=_FONT, fontSize=9, leading=12, textColor=INK),
        "body_bold": ParagraphStyle("body_bold", parent=base["BodyText"], fontName=_FONT_BOLD, fontSize=9, leading=12, textColor=INK),
        "product_name": ParagraphStyle("product_name", parent=base["BodyText"], fontName=_FONT_BOLD, fontSize=9, leading=11, textColor=INK),
        "product_sub": ParagraphStyle("product_sub", parent=base["BodyText"], fontName=_FONT, fontSize=7.5, leading=9, textColor=MUTED),
        "th": ParagraphStyle("th", parent=base["BodyText"], fontName=_FONT_BOLD, fontSize=8, textColor=colors.white, leading=10, alignment=1),
        "td": ParagraphStyle("td", parent=base["BodyText"], fontName=_FONT, fontSize=8.5, textColor=INK, leading=11),
        "td_right": ParagraphStyle("td_right", parent=base["BodyText"], fontName=_FONT, fontSize=8.5, textColor=INK, leading=11, alignment=2),
        "totals_label": ParagraphStyle("totals_label", parent=base["BodyText"], fontName=_FONT, fontSize=9, textColor=INK_SOFT, leading=12),
        "totals_value": ParagraphStyle("totals_value", parent=base["BodyText"], fontName=_FONT_BOLD, fontSize=9, textColor=INK, leading=12, alignment=2),
        "grand_label": ParagraphStyle("grand_label", parent=base["BodyText"], fontName=_FONT_BOLD, fontSize=10.5, textColor=colors.white, leading=13),
        "grand_value": ParagraphStyle("grand_value", parent=base["BodyText"], fontName=_FONT_BOLD, fontSize=11.5, textColor=colors.white, leading=14, alignment=2),
        "footer": ParagraphStyle("footer", parent=base["BodyText"], fontName=_FONT, fontSize=7, textColor=MUTED, leading=9),
    }


def _tenant_block(tenant: dict, styles):
    branding = (tenant or {}).get("branding") or {}
    profile = (tenant or {}).get("profile") or {}
    company = branding.get("company_name") or (tenant or {}).get("name") or "Organization"
    address = branding.get("address") or profile.get("address") or ""
    gstin = branding.get("gstin") or profile.get("gstin") or ""
    pan = branding.get("pan") or profile.get("pan") or ""
    phone = branding.get("phone") or profile.get("phone") or ""
    email = branding.get("email") or profile.get("email") or ""
    lines = [f"<font name='{_FONT_BOLD}' size=14 color='#111119'>{company}</font>"]
    if address:
        lines.append(f"<font size=8 color='#6c6c7a'>{address}</font>")
    detail_bits = []
    if gstin:
        detail_bits.append(f"GSTIN: <b>{gstin}</b>")
    if pan:
        detail_bits.append(f"PAN: <b>{pan}</b>")
    if phone:
        detail_bits.append(f"Ph: {phone}")
    if email:
        detail_bits.append(email)
    if detail_bits:
        lines.append(f"<font size=8 color='#3d3d4a'>{' &nbsp;·&nbsp; '.join(detail_bits)}</font>")
    return Paragraph("<br/>".join(lines), styles["body"])


def _doc_title_band(doc_label: str, doc_meta_pairs, styles):
    """Dark band across full width containing the document title + key meta."""
    left = Paragraph(f"<font name='{_FONT_BOLD}' size=16 color='#ffffff'>{doc_label}</font>", styles["body"])
    right_lines = []
    for lbl, val in doc_meta_pairs:
        right_lines.append(
            f"<font size=7 color='#c9c9d3'>{lbl.upper()}</font>&nbsp;&nbsp;"
            f"<font name='{_FONT_BOLD}' size=9 color='#ffffff'>{val or '—'}</font>"
        )
    right = Paragraph("<br/>".join(right_lines), styles["body"])
    band = Table([[left, right]], colWidths=[80 * mm, 100 * mm])
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), INK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    return band


def _party_block(title: str, party: dict, styles):
    """Bill-to / Ship-to / Vendor party block."""
    lines = [f"<font name='{_FONT_BOLD}' size=7 color='#6c6c7a'>{title.upper()}</font>"]
    lines.append(f"<font name='{_FONT_BOLD}' size=11 color='#111119'>{party.get('name') or '—'}</font>")
    if party.get("address"):
        lines.append(f"<font size=8 color='#3d3d4a'>{party['address']}</font>")
    bits = []
    if party.get("gstin"):
        bits.append(f"GSTIN: <b>{party['gstin']}</b>")
    if party.get("pan"):
        bits.append(f"PAN: <b>{party['pan']}</b>")
    if party.get("phone"):
        bits.append(f"Ph: {party['phone']}")
    if party.get("email"):
        bits.append(party["email"])
    if bits:
        lines.append(f"<font size=8 color='#3d3d4a'>{' &nbsp;·&nbsp; '.join(bits)}</font>")
    p = Paragraph("<br/>".join(lines), styles["body"])
    return p


def _line_items_table(header_row, rows, col_widths, styles):
    header_cells = [Paragraph(h, styles["th"]) for h in header_row]
    data = [header_cells] + rows
    t = Table(data, colWidths=col_widths, repeatRows=1)
    ts = TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), INK),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("BOX", (0, 0), (-1, -1), 0.5, INK),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#d8d8de")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ])
    # Zebra rows
    for i in range(1, len(data)):
        if i % 2 == 0:
            ts.add("BACKGROUND", (0, i), (-1, i), STRIPE)
    t.setStyle(ts)
    return t


def _totals_block(totals, grand_label: str, grand_value: str, styles):
    data = []
    for label, value in totals:
        data.append([
            Paragraph(label, styles["totals_label"]),
            Paragraph(value, styles["totals_value"]),
        ])
    # grand row
    data.append([
        Paragraph(grand_label, styles["grand_label"]),
        Paragraph(grand_value, styles["grand_value"]),
    ])
    t = Table(data, colWidths=[55 * mm, 40 * mm])
    ts = TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, -2), 0.25, colors.HexColor("#d8d8de")),
        # grand row
        ("BACKGROUND", (0, -1), (-1, -1), INK),
        ("TEXTCOLOR", (0, -1), (-1, -1), colors.white),
        ("TOPPADDING", (0, -1), (-1, -1), 8),
        ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
    ])
    t.setStyle(ts)
    return t


def _footer_note(text: str, styles):
    return Paragraph(f"<font size=7 color='#6c6c7a'>{text}</font>", styles["footer"])


def _signature_block(styles):
    left = Paragraph(
        "<font size=8 color='#6c6c7a'>Received the goods in good condition</font><br/><br/><br/>"
        "___________________________<br/>"
        "<font size=8>Receiver's signature</font>",
        styles["body"],
    )
    right = Paragraph(
        "<font size=8 color='#6c6c7a'>For the Company</font><br/><br/><br/>"
        "___________________________<br/>"
        "<font size=8>Authorised signatory</font>",
        styles["body"],
    )
    t = Table([[left, right]], colWidths=[95 * mm, 95 * mm])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    return t


# ============================ PURCHASE ORDER ============================
def generate_po_pdf(po: dict, tenant: dict) -> str:
    styles = _styles()
    path = str(DOCS_DIR / f"po-{po['id']}.pdf")
    d = SimpleDocTemplate(path, pagesize=A4,
                          leftMargin=14 * mm, rightMargin=14 * mm,
                          topMargin=12 * mm, bottomMargin=14 * mm)

    story = []
    # Header — tenant details (left) + big doc title (right)
    tenant_p = _tenant_block(tenant, styles)
    doc_title = Paragraph(
        f"<font name='{_FONT_BOLD}' size=22 color='#111119'>Purchase Order</font><br/>"
        f"<font size=8 color='#6c6c7a'>Original for Vendor</font>",
        styles["body"],
    )
    hdr = Table([[tenant_p, doc_title]], colWidths=[110 * mm, 72 * mm])
    hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    story.append(hdr)
    story.append(Spacer(1, 4))
    story.append(HRFlowable(width="100%", thickness=0.5, color=INK))
    story.append(Spacer(1, 8))

    # Doc title band
    band = _doc_title_band(
        f"PO # {po.get('number', '')}",
        [
            ("PO date", (po.get("created_at") or "")[:10]),
            ("Delivery date", (po.get("delivery_date") or "—")[:10]),
            ("Currency", po.get("currency", "INR")),
            ("Linked PR", po.get("source_pr_number") or "—"),
        ],
        styles,
    )
    story.append(band)
    story.append(Spacer(1, 10))

    # Vendor block
    vendor = {
        "name": po.get("vendor_name") or "—",
        "address": po.get("vendor_address") or "",
        "gstin": po.get("vendor_gstin") or "",
        "phone": po.get("vendor_phone") or "",
        "email": po.get("vendor_email") or "",
    }
    story.append(_party_block("Vendor / Supplier", vendor, styles))
    story.append(Spacer(1, 10))

    # Line items
    total = 0.0
    rows = []
    for i, li in enumerate(po.get("lines") or [], 1):
        qty = float(li.get("quantity") or 0)
        rate = float(li.get("unit_price") or 0)
        amount = qty * rate
        total += amount
        rows.append([
            Paragraph(str(i), styles["td"]),
            Paragraph(
                f"<font name='{_FONT_BOLD}'>{li.get('item_name') or '—'}</font>"
                + (f"<br/><font size=7 color='#6c6c7a'>{li.get('description')}</font>" if li.get('description') else ""),
                styles["td"],
            ),
            Paragraph(li.get("hsn_code") or "—", styles["td"]),
            Paragraph(f"{qty:g}", styles["td_right"]),
            Paragraph(li.get("unit") or "—", styles["td"]),
            Paragraph(_fmt(rate), styles["td_right"]),
            Paragraph(_fmt(amount), styles["td_right"]),
        ])
    if not rows:
        rows.append([Paragraph("—", styles["td"])] * 7)

    story.append(_line_items_table(
        ["#", "Material description", "HSN", "Qty", "Unit", "Rate", "Amount"],
        rows,
        [8 * mm, 66 * mm, 20 * mm, 18 * mm, 16 * mm, 26 * mm, 28 * mm],
        styles,
    ))
    story.append(Spacer(1, 10))

    # Totals
    tax_pct = float(po.get("tax_percent") or 18)
    igst = round(total * tax_pct / 100.0, 2)
    freight = float(po.get("freight") or 0)
    grand = total + igst + freight

    words_block = Paragraph(
        "<font size=7 color='#6c6c7a'>AMOUNT IN WORDS</font><br/>"
        f"<font name='{_FONT_BOLD}' size=9 color='#111119'>{_rupees_in_words(grand)}</font>",
        styles["body"],
    )
    totals_tbl = _totals_block(
        [
            ("Sub-total", _fmt(total)),
            (f"IGST @ {tax_pct:g}%", _fmt(igst)),
            ("Freight", _fmt(freight)),
        ],
        "GRAND TOTAL",
        _fmt(grand),
        styles,
    )
    story.append(Table([[words_block, totals_tbl]], colWidths=[87 * mm, 95 * mm],
                       style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")])))
    story.append(Spacer(1, 14))

    if po.get("notes"):
        story.append(Paragraph(
            f"<font size=7 color='#6c6c7a'>NOTES</font><br/>"
            f"<font size=8 color='#3d3d4a'>{po['notes']}</font>",
            styles["body"],
        ))
        story.append(Spacer(1, 10))

    story.append(_footer_note(
        "<b>Terms &amp; Conditions:</b><br/>"
        "1. Prices quoted are inclusive of packing &amp; forwarding, exclusive of GST.<br/>"
        "2. Delivery to be made at buyer's premises as per schedule.<br/>"
        "3. Payment terms: as agreed, net 30 days from invoice unless stated otherwise.<br/>"
        "4. All disputes subject to local jurisdiction of buyer's registered office.",
        styles,
    ))
    story.append(Spacer(1, 20))
    story.append(_signature_block(styles))

    d.build(story)
    return path


# ============================ DISPATCH ============================
def generate_dispatch_pdf(dispatch: dict, tenant: dict, kind: str = "invoice") -> str:
    labels = {
        "invoice": ("Tax Invoice", "Original for Recipient"),
        "eway": ("E-Way Bill", "Copy for movement of goods"),
        "challan": ("Delivery Challan", "Non-tax document — goods movement only"),
    }
    doc_title, subtitle = labels.get(kind, ("Dispatch Document", ""))

    styles = _styles()
    path = str(DOCS_DIR / f"dispatch-{dispatch['id']}-{kind}.pdf")
    d = SimpleDocTemplate(path, pagesize=A4,
                          leftMargin=14 * mm, rightMargin=14 * mm,
                          topMargin=12 * mm, bottomMargin=14 * mm)

    story = []
    tenant_p = _tenant_block(tenant, styles)
    title_p = Paragraph(
        f"<font name='{_FONT_BOLD}' size=22 color='#111119'>{doc_title}</font><br/>"
        f"<font size=8 color='#6c6c7a'>{subtitle}</font>",
        styles["body"],
    )
    hdr = Table([[tenant_p, title_p]], colWidths=[110 * mm, 72 * mm])
    hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT")]))
    story.append(hdr)
    story.append(Spacer(1, 4))
    story.append(HRFlowable(width="100%", thickness=0.5, color=INK))
    story.append(Spacer(1, 8))

    doc_no_field = {
        "invoice": ("Invoice #", dispatch.get("invoice_number")),
        "eway": ("E-way bill #", dispatch.get("eway_bill_no")),
        "challan": ("Challan #", dispatch.get("challan_number")),
    }[kind]
    band = _doc_title_band(
        doc_no_field[1] or dispatch.get("number", ""),
        [
            ("Dispatch #", dispatch.get("number")),
            ("Date", (dispatch.get("created_at") or "")[:10]),
            ("Sales order", dispatch.get("sales_order_number") or "—"),
            ("Vehicle", dispatch.get("vehicle_no") or "—"),
        ],
        styles,
    )
    story.append(band)
    story.append(Spacer(1, 10))

    # Bill-to / Ship-to
    bill = {
        "name": dispatch.get("customer_name") or "—",
        "address": dispatch.get("customer_address") or dispatch.get("shipping_address") or "",
        "gstin": dispatch.get("customer_gstin") or "",
        "phone": dispatch.get("customer_phone") or "",
        "email": dispatch.get("customer_email") or "",
    }
    ship = {
        "name": dispatch.get("distributor_name") or dispatch.get("customer_name") or "—",
        "address": dispatch.get("shipping_address") or dispatch.get("customer_address") or "",
    }
    parties = Table([[_party_block("Bill to", bill, styles),
                      _party_block("Ship to", ship, styles)]],
                    colWidths=[91 * mm, 91 * mm])
    parties.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(parties)
    story.append(Spacer(1, 10))

    lines = dispatch.get("lines") or []
    rows = []
    subtotal = 0.0
    for i, li in enumerate(lines, 1):
        qty = float(li.get("quantity") or 0)
        rate = float(li.get("unit_price") or 0)
        amount = qty * rate
        subtotal += amount
        product_html = f"<font name='{_FONT_BOLD}'>{li.get('product_name') or '—'}</font>"
        subs = []
        if li.get("product_code"):
            subs.append(li['product_code'])
        if li.get("size"):
            subs.append(li['size'])
        if subs:
            product_html += f"<br/><font size=7 color='#6c6c7a'>{' · '.join(subs)}</font>"
        rows.append([
            Paragraph(str(i), styles["td"]),
            Paragraph(product_html, styles["td"]),
            Paragraph(li.get("hsn_code") or "—", styles["td"]),
            Paragraph(f"{qty:g}", styles["td_right"]),
            Paragraph(li.get("unit") or "—", styles["td"]),
            Paragraph(_fmt(rate), styles["td_right"]),
            Paragraph(_fmt(amount), styles["td_right"]),
        ])
    if not rows:
        val = float(dispatch.get("total_value") or 0)
        subtotal = val
        rows.append([
            Paragraph("1", styles["td"]),
            Paragraph(dispatch.get("customer_name") or "Dispatch", styles["td"]),
            Paragraph("—", styles["td"]),
            Paragraph(f"{float(dispatch.get('total_sqm') or 0):g}", styles["td_right"]),
            Paragraph("SQM", styles["td"]),
            Paragraph(_fmt(val), styles["td_right"]),
            Paragraph(_fmt(val), styles["td_right"]),
        ])

    story.append(_line_items_table(
        ["#", "Product", "HSN", "Qty", "Unit", "Rate", "Amount"],
        rows,
        [8 * mm, 62 * mm, 20 * mm, 18 * mm, 16 * mm, 26 * mm, 32 * mm],
        styles,
    ))
    story.append(Spacer(1, 10))

    gst_amt = float(dispatch.get("gst_amount") or 0)
    tds_amt = float(dispatch.get("tds_amount") or 0)
    freight = float(dispatch.get("freight") or 0)
    gst_pct = float(dispatch.get("gst_percent") or 0)
    tds_pct = float(dispatch.get("tds_percent") or 0)
    total = float(dispatch.get("total_value") or (subtotal + gst_amt - tds_amt + freight))

    totals_rows = [
        ("Sub-total", _fmt(subtotal)),
        (f"GST @ {gst_pct:g}%", _fmt(gst_amt)),
    ]
    if tds_pct or tds_amt:
        totals_rows.append((f"TDS @ {tds_pct:g}% (deducted)", f"-{_fmt(tds_amt)}"))
    if freight:
        totals_rows.append(("Freight & packing", _fmt(freight)))

    grand_label = "GRAND TOTAL" if kind == "invoice" else "VALUE FOR MOVEMENT"
    words_block = Paragraph(
        "<font size=7 color='#6c6c7a'>AMOUNT IN WORDS</font><br/>"
        f"<font name='{_FONT_BOLD}' size=9 color='#111119'>{_rupees_in_words(total)}</font>",
        styles["body"],
    )
    totals_tbl = _totals_block(totals_rows, grand_label, _fmt(total), styles)
    story.append(Table([[words_block, totals_tbl]], colWidths=[87 * mm, 95 * mm],
                       style=TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")])))
    story.append(Spacer(1, 12))

    # Kind-specific footer note
    if kind == "eway":
        story.append(_footer_note(
            "This is a computer-generated e-Way bill summary. Please carry a printed copy along with the invoice and challan for verification during transit.",
            styles,
        ))
    elif kind == "challan":
        story.append(_footer_note(
            "This is a Delivery Challan issued under Rule 55 of CGST Rules. It accompanies the goods and is not valid as a tax invoice.",
            styles,
        ))
    else:
        story.append(_footer_note(
            "<b>Declaration:</b> We declare that this invoice shows the actual price of the goods described and that all particulars are true and correct.",
            styles,
        ))

    story.append(Spacer(1, 20))
    story.append(_signature_block(styles))
    d.build(story)
    return path
