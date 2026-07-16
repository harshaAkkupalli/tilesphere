"""TileSphere branded email templates + SMTP send.
All templates render inline-CSS HTML that survives every major mail client
(Gmail, Outlook, Apple Mail). "A Projexino Product" tagline is baked in.
"""
from __future__ import annotations

from typing import Optional, Dict, Any
from email.message import EmailMessage
import os
import logging

logger = logging.getLogger("tilesphere.email")

# ── Brand tokens ───────────────────────────────────────────────────────────
BRAND = {
    "name": "TileSphere",
    "tagline": "A Projexino Product",
    "primary": "#f97316",     # orange-500
    "primary_dark": "#ea580c",
    "accent": "#ec4899",      # pink-500
    "text": "#0f172a",
    "muted": "#64748b",
    "bg": "#f8fafc",
    "card": "#ffffff",
    "footer_bg": "#0f172a",
    "footer_text": "#94a3b8",
    "logo_letters": ["T", "S"],  # mini SVG logo
}


def _svg_logo_data_uri(size: int = 44) -> str:
    """Compact inline SVG logo (mail-client safe). Renders TS glyph on gradient."""
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 44 44">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="{BRAND["primary"]}"/>'
        f'<stop offset="1" stop-color="{BRAND["accent"]}"/>'
        '</linearGradient></defs>'
        '<rect x="0" y="0" width="44" height="44" rx="10" fill="url(#g)"/>'
        '<text x="22" y="29" text-anchor="middle" font-family="Helvetica,Arial,sans-serif" '
        'font-weight="900" font-size="20" fill="#ffffff">TS</text>'
        '</svg>'
    )
    import base64
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def render_welcome_email(
    *, contact_name: str, company_name: str, portal: str, plan_name: str,
    is_trial: bool, trial_days: Optional[int], trial_end: Optional[str],
    login_url: str, login_email: str, temp_password: str,
) -> Dict[str, str]:
    """Return { subject, html, text } for the welcome / account-activation email."""
    subject = f"Welcome to {BRAND['name']} — {company_name} portal is live"
    logo_uri = _svg_logo_data_uri(48)

    if is_trial:
        plan_line = f"Your <b>{plan_name}</b> free trial is active for the next <b>{trial_days} day(s)</b>"
        if trial_end:
            plan_line += f", ending on <b>{str(trial_end)[:10]}</b>."
        else:
            plan_line += "."
    else:
        plan_line = f"You're subscribed to <b>{plan_name}</b> — enjoy the full experience."

    portal_pretty = portal.title() if portal else "Organization"

    # ── HTML (table-based for max compatibility) ──
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{subject}</title></head>
<body style="margin:0;padding:0;background:{BRAND['bg']};font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;color:{BRAND['text']};-webkit-font-smoothing:antialiased">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:{BRAND['bg']};padding:32px 12px">
<tr><td align="center">
<table role="presentation" width="600" cellspacing="0" cellpadding="0" style="max-width:600px;width:100%;background:{BRAND['card']};border-radius:20px;overflow:hidden;box-shadow:0 12px 32px rgba(15,23,42,0.08)">

  <!-- HEADER -->
  <tr><td style="background:linear-gradient(135deg,{BRAND['primary']} 0%,{BRAND['accent']} 100%);padding:28px 36px;">
    <table width="100%"><tr>
      <td style="vertical-align:middle">
        <img src="{logo_uri}" width="48" height="48" alt="TileSphere" style="border-radius:10px;display:block">
      </td>
      <td style="vertical-align:middle;padding-left:14px;color:#ffffff;font-weight:900;letter-spacing:-0.5px;font-size:24px">
        {BRAND['name']}
        <div style="font-size:10px;font-weight:600;letter-spacing:2px;opacity:.85;text-transform:uppercase;margin-top:2px">{BRAND['tagline']}</div>
      </td>
      <td align="right" style="vertical-align:middle;color:#ffffff;font-size:11px;font-weight:600;letter-spacing:2px;text-transform:uppercase;opacity:.9">
        {portal_pretty} Portal
      </td>
    </tr></table>
  </td></tr>

  <!-- HERO -->
  <tr><td style="padding:36px 36px 12px 36px">
    <div style="font-size:12px;font-weight:800;letter-spacing:2px;text-transform:uppercase;color:{BRAND['primary_dark']}">Welcome aboard</div>
    <h1 style="margin:8px 0 6px 0;font-size:30px;line-height:1.15;font-weight:900;letter-spacing:-0.5px;color:{BRAND['text']}">
      Hi {contact_name},<br/>your <span style="background:linear-gradient(90deg,{BRAND['primary']},{BRAND['accent']});-webkit-background-clip:text;background-clip:text;color:transparent">{company_name}</span> portal is live.
    </h1>
    <p style="margin:14px 0 0 0;color:{BRAND['muted']};font-size:15px;line-height:1.6">{plan_line}</p>
  </td></tr>

  <!-- CREDENTIALS CARD -->
  <tr><td style="padding:16px 36px 8px 36px">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #e2e8f0;border-radius:14px;background:#f8fafc">
      <tr><td style="padding:20px 22px">
        <div style="font-size:11px;font-weight:800;letter-spacing:1.5px;text-transform:uppercase;color:{BRAND['muted']};margin-bottom:10px">Your credentials</div>
        <div style="font-size:14px;line-height:1.9">
          <div><span style="display:inline-block;width:110px;color:{BRAND['muted']};font-size:12px;text-transform:uppercase;letter-spacing:1px;font-weight:700">Email</span> <span style="font-family:ui-monospace,Menlo,monospace;font-weight:700">{login_email}</span></div>
          <div><span style="display:inline-block;width:110px;color:{BRAND['muted']};font-size:12px;text-transform:uppercase;letter-spacing:1px;font-weight:700">Password</span> <span style="font-family:ui-monospace,Menlo,monospace;font-weight:900;background:#fff7ed;border:1px dashed {BRAND['primary']};padding:4px 10px;border-radius:6px;color:{BRAND['primary_dark']}">{temp_password}</span></div>
        </div>
        <div style="margin-top:10px;font-size:11px;color:{BRAND['muted']};font-style:italic">For your security you'll be asked to change this password on first login.</div>
      </td></tr>
    </table>
  </td></tr>

  <!-- LOGIN CTA -->
  <tr><td style="padding:22px 36px 8px 36px" align="center">
    <a href="{login_url}" target="_blank" style="display:inline-block;background:linear-gradient(135deg,{BRAND['primary']},{BRAND['accent']});color:#ffffff;font-weight:900;font-size:15px;letter-spacing:0.5px;padding:14px 34px;border-radius:999px;text-decoration:none;box-shadow:0 10px 24px rgba(249,115,22,0.35)">
      Open your portal →
    </a>
    <div style="margin-top:12px;font-size:11px;color:{BRAND['muted']};font-family:ui-monospace,Menlo,monospace;word-break:break-all">
      or copy: {login_url}
    </div>
  </td></tr>

  <!-- BULLETS -->
  <tr><td style="padding:8px 36px 24px 36px">
    <table role="presentation" width="100%"><tr>
      <td style="padding:8px 0;font-size:13px;color:{BRAND['text']};line-height:1.55">
        <div style="font-size:11px;font-weight:800;letter-spacing:1.5px;text-transform:uppercase;color:{BRAND['primary_dark']};margin:6px 0 8px 0">What's next</div>
        <ul style="margin:0;padding-left:18px;color:{BRAND['muted']}">
          <li>Log in with the credentials above.</li>
          <li>Invite your team from <b>Team &amp; staff</b>.</li>
          <li>Configure your first {'trial ' if is_trial else ''}workflow in a few clicks.</li>
          {'<li>Upgrade to a paid plan any time before your trial ends to keep everything.</li>' if is_trial else ''}
        </ul>
      </td>
    </tr></table>
  </td></tr>

  <!-- FOOTER -->
  <tr><td style="background:{BRAND['footer_bg']};color:{BRAND['footer_text']};padding:22px 36px;font-size:11px;line-height:1.6">
    <div style="font-weight:800;color:#ffffff;letter-spacing:0.3px">{BRAND['name']}</div>
    <div style="text-transform:uppercase;letter-spacing:2px;font-weight:700;font-size:9px;margin-top:2px;opacity:.9">{BRAND['tagline']}</div>
    <div style="margin-top:10px">Need help? Reply to this email or write to <a href="mailto:support@projexino.com" style="color:#fbbf24;text-decoration:none">support@projexino.com</a>.</div>
    <div style="margin-top:12px;opacity:.7">You're receiving this because your registration for {company_name} was approved by our team.</div>
  </td></tr>

</table>
</td></tr>
</table>
</body></html>"""

    # ── Plain-text fallback ──
    text_lines = [
        f"Hi {contact_name},",
        "",
        f"Welcome to {BRAND['name']} — your {company_name} {portal_pretty} portal is live.",
    ]
    if is_trial:
        text_lines.append(f"Your {plan_name} free trial is active for the next {trial_days} day(s)"
                          + (f", ending on {str(trial_end)[:10]}." if trial_end else "."))
    else:
        text_lines.append(f"You're subscribed to {plan_name} — full experience unlocked.")
    text_lines += [
        "",
        f"Login URL: {login_url}",
        f"Email:     {login_email}",
        f"Password:  {temp_password}   (you'll be asked to change this on first login)",
        "",
        f"— The {BRAND['name']} team",
        f"{BRAND['tagline']} · support@projexino.com",
    ]
    text = "\n".join(text_lines)
    return {"subject": subject, "html": html, "text": text}


# ── Generic branded notification email ────────────────────────────────────
def render_notification_email(
    *, subject: str, kicker: str, heading_html: str, intro_html: str,
    rows: Optional[list] = None, cta_label: Optional[str] = None, cta_url: Optional[str] = None,
    note: Optional[str] = None,
) -> Dict[str, str]:
    """Branded shell (TileSphere logo + 'A Projexino Product') for any notification.
    rows: list of (label, value) tuples — falsy values are skipped."""
    logo_uri = _svg_logo_data_uri(48)
    rows = [(l, v) for (l, v) in (rows or []) if v not in (None, "", 0) or v == 0]

    rows_html = "".join(
        f'<div style="padding:7px 0;border-bottom:1px solid #eef2f7;font-size:14px;line-height:1.5">'
        f'<span style="display:inline-block;min-width:130px;vertical-align:top;color:{BRAND["muted"]};font-size:11px;text-transform:uppercase;letter-spacing:1px;font-weight:700">{l}</span>'
        f'<span style="font-weight:700;word-break:break-word">{v}</span></div>'
        for l, v in rows
    )
    details_block = (
        f'<tr><td style="padding:14px 36px 6px 36px">'
        f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #e2e8f0;border-radius:14px;background:#f8fafc">'
        f'<tr><td style="padding:18px 22px">{rows_html}</td></tr></table></td></tr>'
    ) if rows_html else ""

    cta_block = (
        f'<tr><td style="padding:22px 36px 10px 36px" align="center">'
        f'<a href="{cta_url}" target="_blank" style="display:inline-block;background:linear-gradient(135deg,{BRAND["primary"]},{BRAND["accent"]});color:#ffffff;font-weight:900;font-size:15px;letter-spacing:0.5px;padding:14px 34px;border-radius:999px;text-decoration:none;box-shadow:0 10px 24px rgba(249,115,22,0.35)">{cta_label}</a>'
        f'<div style="margin-top:12px;font-size:11px;color:{BRAND["muted"]};font-family:ui-monospace,Menlo,monospace;word-break:break-all">or copy: {cta_url}</div>'
        f'</td></tr>'
    ) if cta_label and cta_url else ""

    note_block = (
        f'<tr><td style="padding:6px 36px 20px 36px"><p style="margin:8px 0 0 0;color:{BRAND["muted"]};font-size:12px;line-height:1.6;font-style:italic">{note}</p></td></tr>'
    ) if note else '<tr><td style="padding:0 36px 20px 36px"></td></tr>'

    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{subject}</title></head>
<body style="margin:0;padding:0;background:{BRAND['bg']};font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif;color:{BRAND['text']};-webkit-font-smoothing:antialiased">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:{BRAND['bg']};padding:32px 12px">
<tr><td align="center">
<table role="presentation" width="600" cellspacing="0" cellpadding="0" style="max-width:600px;width:100%;background:{BRAND['card']};border-radius:20px;overflow:hidden;box-shadow:0 12px 32px rgba(15,23,42,0.08)">
  <tr><td style="background:linear-gradient(135deg,{BRAND['primary']} 0%,{BRAND['accent']} 100%);padding:28px 36px;">
    <table width="100%"><tr>
      <td style="vertical-align:middle"><img src="{logo_uri}" width="48" height="48" alt="TileSphere" style="border-radius:10px;display:block"></td>
      <td style="vertical-align:middle;padding-left:14px;color:#ffffff;font-weight:900;letter-spacing:-0.5px;font-size:24px">
        {BRAND['name']}
        <div style="font-size:10px;font-weight:600;letter-spacing:2px;opacity:.85;text-transform:uppercase;margin-top:2px">{BRAND['tagline']}</div>
      </td>
    </tr></table>
  </td></tr>
  <tr><td style="padding:36px 36px 4px 36px">
    <div style="font-size:12px;font-weight:800;letter-spacing:2px;text-transform:uppercase;color:{BRAND['primary_dark']}">{kicker}</div>
    <h1 style="margin:8px 0 6px 0;font-size:26px;line-height:1.2;font-weight:900;letter-spacing:-0.5px;color:{BRAND['text']}">{heading_html}</h1>
    <p style="margin:12px 0 0 0;color:{BRAND['muted']};font-size:15px;line-height:1.6">{intro_html}</p>
  </td></tr>
  {details_block}
  {cta_block}
  {note_block}
  <tr><td style="background:{BRAND['footer_bg']};color:{BRAND['footer_text']};padding:22px 36px;font-size:11px;line-height:1.6">
    <div style="font-weight:800;color:#ffffff;letter-spacing:0.3px">{BRAND['name']}</div>
    <div style="text-transform:uppercase;letter-spacing:2px;font-weight:700;font-size:9px;margin-top:2px;opacity:.9">{BRAND['tagline']}</div>
    <div style="margin-top:10px">Need help? Write to <a href="mailto:support@projexino.com" style="color:#fbbf24;text-decoration:none">support@projexino.com</a>.</div>
  </td></tr>
</table>
</td></tr>
</table>
</body></html>"""

    import re as _re
    text_lines = [kicker.upper(), "", _re.sub(r"<[^>]+>", "", heading_html), "", _re.sub(r"<[^>]+>", "", intro_html), ""]
    for l, v in rows:
        text_lines.append(f"{l}: {_re.sub(r'<[^>]+>', '', str(v))}")
    if cta_label and cta_url:
        text_lines += ["", f"{_re.sub(r'<[^>]+>', '', cta_label)}: {cta_url}"]
    if note:
        text_lines += ["", _re.sub(r"<[^>]+>", "", note)]
    text_lines += ["", f"— The {BRAND['name']} team", f"{BRAND['tagline']} · support@projexino.com"]
    return {"subject": subject, "html": html, "text": "\n".join(text_lines)}


# ── SMTP send helper (async) ──────────────────────────────────────────────
async def send_via_smtp(
    *, smtp_host: str, smtp_port: int, smtp_user: str, smtp_password: str,
    from_email: str, from_name: str,
    to_email: str, subject: str, html: str, text: str,
    use_tls: bool = True,
) -> Dict[str, Any]:
    """Send a MIME multipart/alternative email via async SMTP.
    Returns { ok: bool, error?: str }.
    """
    msg = EmailMessage()
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    try:
        import aiosmtplib
        # Prefer STARTTLS on 587 by default; SSL on 465 when use_tls=False+port=465
        if smtp_port == 465:
            await aiosmtplib.send(
                msg, hostname=smtp_host, port=smtp_port,
                username=smtp_user, password=smtp_password, use_tls=True, timeout=15,
            )
        else:
            await aiosmtplib.send(
                msg, hostname=smtp_host, port=smtp_port,
                username=smtp_user, password=smtp_password,
                start_tls=use_tls, timeout=15,
            )
        logger.info(f"[email] Sent '{subject}' → {to_email}")
        return {"ok": True}
    except Exception as e:
        logger.error(f"[email] SMTP send failed → {to_email}: {e}")
        return {"ok": False, "error": str(e)}
