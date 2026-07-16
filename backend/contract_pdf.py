"""
TileSphere Contract PDF generator.
Renders a branded subscription contract using reportlab.
"""
import os
from datetime import datetime
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, HRFlowable,
)

ORANGE = colors.HexColor("#ff7a3d")
PINK = colors.HexColor("#ff4d8d")
DARK = colors.HexColor("#0a0a14")
GREY = colors.HexColor("#444451")
LIGHT_GREY = colors.HexColor("#e8e8ee")

CONTRACTS_DIR = Path("/app/backend/storage/contracts")
CONTRACTS_DIR.mkdir(parents=True, exist_ok=True)


def _ts_styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("title", parent=base["Heading1"], fontName="Helvetica-Bold",
                                 fontSize=26, leading=30, textColor=DARK, spaceAfter=6),
        "subtitle": ParagraphStyle("subtitle", parent=base["Normal"], fontName="Helvetica",
                                    fontSize=11, leading=14, textColor=GREY, spaceAfter=18),
        "h2": ParagraphStyle("h2", parent=base["Heading2"], fontName="Helvetica-Bold",
                              fontSize=14, leading=18, textColor=ORANGE, spaceBefore=12, spaceAfter=6),
        "body": ParagraphStyle("body", parent=base["Normal"], fontName="Helvetica",
                                fontSize=10, leading=14, textColor=DARK),
        "small": ParagraphStyle("small", parent=base["Normal"], fontName="Helvetica",
                                 fontSize=8, leading=10, textColor=GREY),
        "totalv": ParagraphStyle("totalv", parent=base["Normal"], fontName="Helvetica-Bold",
                                  fontSize=18, leading=22, textColor=DARK),
    }


def _header(canvas, doc):
    canvas.saveState()
    width, height = A4
    # Top bar
    canvas.setFillColor(ORANGE)
    canvas.rect(0, height - 0.4 * inch, width, 0.4 * inch, stroke=0, fill=1)
    canvas.setFillColor(colors.white)
    canvas.setFont("Helvetica-Bold", 12)
    canvas.drawString(0.5 * inch, height - 0.28 * inch, "TileSphere")
    canvas.setFont("Helvetica", 9)
    canvas.drawRightString(width - 0.5 * inch, height - 0.28 * inch, "An ecosystem by Projexino")
    # Footer
    canvas.setFillColor(GREY)
    canvas.setFont("Helvetica", 8)
    canvas.drawString(0.5 * inch, 0.4 * inch, f"Contract generated {datetime.utcnow().strftime('%d %b %Y · %H:%M UTC')}")
    canvas.drawRightString(width - 0.5 * inch, 0.4 * inch, f"Page {doc.page}")
    canvas.restoreState()


def _tnc_paragraphs(styles):
    items = [
        ("1. Service definition",
         "TileSphere (the “Platform”), operated by Projexino, is a software-as-a-service offering covering ERP, CRM, manufacturing, warehouse, distributor and vendor workflows. The Customer is granted a non-exclusive, non-transferable, revocable licence to use the Platform for the term of this contract."),
        ("2. Subscription term",
         "The subscription term begins on the activation date and renews automatically per the chosen billing cycle (monthly or yearly) unless cancelled with 30 days' written notice prior to renewal."),
        ("3. Fees & taxes",
         "The customer agrees to pay the plan and add-on fees as listed in this contract. All fees are exclusive of GST (currently 18%, included in the Total). Late payments may attract interest at 1.5% per month or the maximum permitted by law."),
        ("4. Data ownership",
         "The Customer retains all rights to data they upload. Projexino acts as a data processor and will not sell, share, or expose Customer data to third parties without explicit consent, except as required by law."),
        ("5. Service-level agreement",
         "Projexino targets 99.5% monthly uptime on the Basic plan, 99.7% on Premium and 99.9% on Enterprise. Scheduled maintenance windows are excluded. Service credits are issued as account credit when targets are missed."),
        ("6. Refund policy",
         "The Customer may cancel within 14 days of first activation for a full refund. Beyond 14 days, the current billing period is non-refundable but renewals can be cancelled."),
        ("7. Limitation of liability",
         "Projexino's aggregate liability under this contract shall not exceed the fees paid by the Customer in the preceding 12 months. Neither party shall be liable for indirect, incidental or consequential damages."),
        ("8. Confidentiality",
         "Both parties agree to keep confidential information confidential for a period of 3 years following termination, except where disclosure is required by law."),
        ("9. Termination",
         "Either party may terminate this contract for material breach not cured within 30 days of written notice. Upon termination the Customer may export their data within 60 days, after which it will be securely destroyed."),
        ("10. Governing law & jurisdiction",
         "This contract shall be governed by the laws of India. Any dispute shall be subject to the exclusive jurisdiction of the courts at Mumbai, Maharashtra."),
    ]
    out = []
    for h, p in items:
        out.append(Paragraph(f"<b>{h}</b>", styles["body"]))
        out.append(Spacer(1, 2))
        out.append(Paragraph(p, styles["body"]))
        out.append(Spacer(1, 8))
    return out


def generate_contract_pdf(subscription: dict, plan: dict, included_roles: list = None) -> str:
    """Generate the contract PDF and return its filesystem path."""
    sub_id = subscription["id"]
    filename = f"contract-{sub_id}.pdf"
    path = CONTRACTS_DIR / filename

    styles = _ts_styles()
    doc = SimpleDocTemplate(
        str(path), pagesize=A4,
        leftMargin=0.6 * inch, rightMargin=0.6 * inch,
        topMargin=0.8 * inch, bottomMargin=0.8 * inch,
        title=f"TileSphere Contract · {subscription.get('company_name', '')}",
        author="Projexino",
    )

    story = []

    story.append(Paragraph("Subscription Contract", styles["title"]))
    story.append(Paragraph(
        f"Between <b>Projexino</b> (TileSphere) and <b>{subscription.get('company_name', '—')}</b> &nbsp;·&nbsp; Contract #{sub_id[:8].upper()}",
        styles["subtitle"]
    ))
    story.append(HRFlowable(width="100%", thickness=1, color=ORANGE, spaceAfter=12))

    # Customer block
    story.append(Paragraph("Customer", styles["h2"]))
    customer_data = [
        ["Company", subscription.get("company_name", "—")],
        ["Contact", subscription.get("contact_name", "—")],
        ["Email", subscription.get("email", "—")],
        ["Phone", subscription.get("phone", "—") or "—"],
        ["Portal", subscription.get("portal", "—")],
    ]
    t = Table(customer_data, colWidths=[1.5 * inch, 4.5 * inch])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), LIGHT_GREY),
        ("TEXTCOLOR", (0, 0), (-1, -1), DARK),
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("PADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, LIGHT_GREY),
    ]))
    story.append(t)
    story.append(Spacer(1, 10))

    # Plan block
    story.append(Paragraph("Plan & Pricing", styles["h2"]))
    plan_data = [
        ["Plan", f"{plan.get('name', '—')} ({plan.get('code', '—')})"],
        ["Tagline", plan.get("tagline", "—")],
        ["Billing cycle", subscription.get("billing_cycle", "—")],
        ["Storage", f"{plan.get('storage_gb', '—')} GB"],
        ["User cap", str(plan.get("max_users_default", "—"))],
        ["Marketplace", "Included" if plan.get("marketplace_access") else "Available as add-on"],
        ["Trial period", f"{plan.get('trial_days', 0)} days"],
        ["Support level", plan.get("support_level", "—") or "—"],
    ]
    t = Table(plan_data, colWidths=[1.5 * inch, 4.5 * inch])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), LIGHT_GREY),
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("PADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, LIGHT_GREY),
    ]))
    story.append(t)

    # Features
    story.append(Spacer(1, 10))
    story.append(Paragraph("<b>What's included</b>", styles["body"]))
    story.append(Spacer(1, 4))
    for feat in (plan.get("features") or []):
        story.append(Paragraph(f"• {feat}", styles["body"]))

    # Included roles
    if included_roles:
        story.append(Spacer(1, 10))
        story.append(Paragraph("<b>Included roles &amp; limits</b>", styles["body"]))
        story.append(Spacer(1, 4))
        rows = [["Role", "Code", "Range"]]
        plan_key = plan.get("code", "").lower()
        for r in included_roles:
            mn = r.get(f"min_in_{plan_key}", 0)
            mx = r.get(f"max_in_{plan_key}", 0)
            if mx > 0:
                range_str = f"{mn}" if mn == mx else f"{mn}–{mx}"
                rows.append([r.get("name", "—"), r.get("code", "—"), range_str])
        if len(rows) > 1:
            t = Table(rows, colWidths=[2.6 * inch, 2.2 * inch, 1.2 * inch])
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), ORANGE),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("PADDING", (0, 0), (-1, -1), 5),
                ("LINEBELOW", (0, 0), (-1, -1), 0.25, LIGHT_GREY),
            ]))
            story.append(t)

    # Total
    story.append(Spacer(1, 14))
    story.append(HRFlowable(width="100%", thickness=1, color=ORANGE))
    story.append(Spacer(1, 6))
    total_rows = [
        ["Subtotal", f"₹{subscription.get('subtotal', 0):,.2f}"],
        ["Discount", f"₹{subscription.get('discount', 0):,.2f}"],
        ["GST 18%", f"₹{subscription.get('tax', 0):,.2f}"],
    ]
    t = Table(total_rows, colWidths=[4.5 * inch, 1.5 * inch])
    t.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("PADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(t)
    story.append(Spacer(1, 4))
    grand = Table([["TOTAL", f"₹{subscription.get('total_price', 0):,.2f} / {('yr' if subscription.get('billing_cycle') == 'YEARLY' else 'mo')}"]],
                  colWidths=[4.5 * inch, 1.5 * inch])
    grand.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), DARK),
        ("TEXTCOLOR", (0, 0), (-1, -1), colors.white),
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 14),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("PADDING", (0, 0), (-1, -1), 10),
    ]))
    story.append(grand)

    # T&Cs
    story.append(PageBreak())
    story.append(Paragraph("Terms &amp; Conditions", styles["title"]))
    story.append(Paragraph("Governing document for this subscription.", styles["subtitle"]))
    story.append(HRFlowable(width="100%", thickness=1, color=ORANGE, spaceAfter=10))
    story.extend(_tnc_paragraphs(styles))

    # Signatures
    story.append(Spacer(1, 18))
    sig_rows = [
        ["For Projexino", "", "For " + (subscription.get("company_name", "Customer") or "Customer")],
        ["", "", ""],
        ["__________________________", "", "__________________________"],
        ["Authorised signatory", "", subscription.get("contact_name", "Authorised signatory") or "Authorised signatory"],
        [f"Date: {datetime.utcnow().strftime('%d %b %Y')}", "", "Date: ____________________"],
    ]
    t = Table(sig_rows, colWidths=[2.6 * inch, 0.6 * inch, 2.6 * inch])
    t.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("PADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(t)

    doc.build(story, onFirstPage=_header, onLaterPages=_header)
    return str(path)
