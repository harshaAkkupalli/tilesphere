"""
CeraNexus by Projexino — Multi-tenant B2B SaaS backend.
FastAPI + MongoDB with JWT auth, tenant isolation (app-layer RLS),
PENDING_APPROVAL gating and Super Admin control.
"""
from dotenv import load_dotenv
from pathlib import Path

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

import os
import re
import secrets
import logging
from email_utils import render_welcome_email, render_notification_email, send_via_smtp
import uuid
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Literal, Dict, Any

import bcrypt
import jwt
import requests
from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request, Response, UploadFile, File
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field, EmailStr, ConfigDict
from starlette.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_MINUTES = 60 * 24 * 30  # 30-day sessions — credentials never time-expire

# Brute force lockout
LOGIN_MAX_ATTEMPTS = 10
LOGIN_LOCKOUT_MINUTES = 3

# Object storage
STORAGE_URL = "https://integrations.emergentagent.com/objstore/api/v1/storage"
APP_NAME = "ceranexus"
_storage_key: Optional[str] = None

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("ceranexus")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


def get_jwt_secret() -> str:
    return os.environ["JWT_SECRET"]


def create_access_token(user_id: str, email: str, role: str, tenant_id: Optional[str]) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "role": role,
        "tenant_id": tenant_id,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_MINUTES),
        "type": "access",
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


def sanitize_user(doc: dict) -> dict:
    doc = {**doc}
    doc.pop("password_hash", None)
    doc.pop("_id", None)
    return doc


def sanitize_doc(doc):
    """Recursively strip `_id` and convert ObjectId/datetime to JSON-safe values."""
    from bson import ObjectId
    if doc is None:
        return doc
    if isinstance(doc, list):
        return [sanitize_doc(x) for x in doc]
    if isinstance(doc, dict):
        out = {}
        for k, v in doc.items():
            if k == "_id":
                continue
            out[k] = sanitize_doc(v)
        return out
    if isinstance(doc, ObjectId):
        return str(doc)
    if isinstance(doc, datetime):
        return doc.isoformat()
    return doc


# ---------- Object storage helpers ----------
def init_storage() -> Optional[str]:
    global _storage_key
    if _storage_key:
        return _storage_key
    key = os.environ.get("EMERGENT_LLM_KEY")
    if not key:
        logger.warning("EMERGENT_LLM_KEY not set; uploads disabled")
        return None
    try:
        resp = requests.post(f"{STORAGE_URL}/init", json={"emergent_key": key}, timeout=30)
        resp.raise_for_status()
        _storage_key = resp.json()["storage_key"]
        logger.info("Object storage initialized")
        return _storage_key
    except Exception as e:
        logger.error("Storage init failed: %s", e)
        return None


def put_object(path: str, data: bytes, content_type: str) -> dict:
    k = init_storage()
    if not k:
        raise HTTPException(status_code=500, detail="Object storage unavailable")
    resp = requests.put(
        f"{STORAGE_URL}/objects/{path}",
        headers={"X-Storage-Key": k, "Content-Type": content_type},
        data=data, timeout=120,
    )
    if resp.status_code == 403:
        # refresh key once
        global _storage_key
        _storage_key = None
        k = init_storage()
        resp = requests.put(
            f"{STORAGE_URL}/objects/{path}",
            headers={"X-Storage-Key": k, "Content-Type": content_type},
            data=data, timeout=120,
        )
    resp.raise_for_status()
    return resp.json()


def get_object(path: str):
    k = init_storage()
    if not k:
        raise HTTPException(status_code=500, detail="Object storage unavailable")
    resp = requests.get(f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": k}, timeout=60)
    resp.raise_for_status()
    return resp.content, resp.headers.get("Content-Type", "application/octet-stream")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
Role = Literal["SUPER_ADMIN", "VENDOR_ADMIN", "VENDOR_STAFF", "BUYER", "ORG_ADMIN",
               "PROCUREMENT_MANAGER", "INVENTORY_MANAGER", "FINANCE_MANAGER",
               "SALES_MANAGER", "PRODUCTION_MANAGER", "CRM_EXECUTIVE", "WAREHOUSE_EXECUTIVE",
               "WAREHOUSE_MANAGER"]
AccountStatus = Literal["PENDING_APPROVAL", "APPROVED", "SUSPENDED", "REJECTED"]
TenantStatus = Literal["PENDING_APPROVAL", "APPROVED", "SUSPENDED", "REJECTED"]


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    full_name: str = Field(min_length=2)
    role: Literal["VENDOR_ADMIN", "BUYER"] = "VENDOR_ADMIN"
    organization_name: Optional[str] = None  # required for VENDOR_ADMIN
    slug: Optional[str] = None  # vendor portal slug


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ApprovalAction(BaseModel):
    action: Literal["APPROVE", "REJECT", "SUSPEND", "ACTIVATE"]
    note: Optional[str] = None


class BrandingUpdate(BaseModel):
    company_name: Optional[str] = None
    logo_url: Optional[str] = None
    primary_color: Optional[str] = None
    secondary_color: Optional[str] = None
    slug: Optional[str] = None
    address: Optional[str] = None
    tax_id: Optional[str] = None
    contact_email: Optional[EmailStr] = None
    contact_phone: Optional[str] = None


class CatalogItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    tile_size: str  # e.g. "600x600mm"
    finish: str  # e.g. Matte, Glossy, Polished, Rustic
    batch_number: str
    shade_code: str  # tone code
    grade: str  # e.g. Premium, Standard, Commercial
    boxes_available: int = 0
    pallets_available: int = 0
    price_per_box: float = 0.0
    description: Optional[str] = None


class CatalogCreate(BaseModel):
    name: str
    tile_size: str
    finish: str
    batch_number: str
    shade_code: str
    grade: str
    boxes_available: int = 0
    pallets_available: int = 0
    price_per_box: float = 0.0
    description: Optional[str] = None


class RFQCreate(BaseModel):
    title: str
    tile_size: str
    finish: str
    quantity_boxes: int
    target_price: Optional[float] = None
    notes: Optional[str] = None
    vendor_tenant_id: Optional[str] = None  # buyer can target specific vendor


class BidCreate(BaseModel):
    price_per_box: float
    delivery_days: int
    notes: Optional[str] = None


class OrderCreate(BaseModel):
    buyer_id: str
    catalog_item_id: str
    quantity_boxes: int
    total_price: float


class MilestoneUpdate(BaseModel):
    stage: Literal["RAW_MATERIAL", "KILN_FIRING", "QA", "DISPATCHED"]
    note: Optional[str] = None


# ---------------------------------------------------------------------------
# Auth dependency
# ---------------------------------------------------------------------------
async def get_current_user(request: Request) -> dict:
    token = request.cookies.get("access_token")
    if not token:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            token = header.split(" ", 1)[1]
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")
    user = await db.users.find_one({"id": payload["sub"]})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return user


async def require_approved(user: dict = Depends(get_current_user)) -> dict:
    """Gatekeeper: blocks any user whose status != APPROVED."""
    if user.get("role") == "SUPER_ADMIN":
        return user  # super admin bypasses tenant gating
    if user.get("account_status") != "APPROVED":
        raise HTTPException(
            status_code=403,
            detail="Pending Super Admin Approval. Your account is not yet activated.",
        )
    # Also verify tenant is approved (for vendor users)
    tenant_id = user.get("tenant_id")
    if tenant_id:
        tenant = await db.tenants.find_one({"id": tenant_id})
        if not tenant:
            raise HTTPException(status_code=403, detail="Tenant not found")
        if tenant.get("status") not in ("APPROVED", "ACTIVE"):
            raise HTTPException(
                status_code=403,
                detail=f"Tenant organization is {tenant.get('status')}. Contact Projexino Super Admin.",
            )
    return user


async def require_super_admin(user: dict = Depends(get_current_user)) -> dict:
    if user.get("role") != "SUPER_ADMIN":
        raise HTTPException(status_code=403, detail="Super Admin access required")
    return user


async def require_vendor(user: dict = Depends(require_approved)) -> dict:
    if user.get("role") not in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        raise HTTPException(status_code=403, detail="Vendor access required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=403, detail="No tenant assigned")
    return user


async def require_distributor(user: dict = Depends(require_approved)) -> dict:
    if user.get("role") not in ("DISTRIBUTOR",):
        raise HTTPException(status_code=403, detail="Distributor access required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=403, detail="No tenant assigned")
    return user


async def require_vendor_or_distributor(user: dict = Depends(require_approved)) -> dict:
    if user.get("role") not in ("VENDOR_ADMIN", "VENDOR_STAFF", "DISTRIBUTOR"):
        raise HTTPException(status_code=403, detail="Vendor or Distributor access required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=403, detail="No tenant assigned")
    return user


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(title="CeraNexus API", version="1.0.0")
api = APIRouter(prefix="/api")


@api.get("/")
async def root():
    return {"service": "CeraNexus", "company": "Projexino", "status": "ok"}


# ---------------- Auth ----------------
def set_auth_cookie(response: Response, token: str):
    response.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=ACCESS_TOKEN_MINUTES * 60,
        path="/",
    )


@api.post("/auth/register")
async def register(body: RegisterRequest, response: Response):
    # Self-service registration is removed in TileSphere.
    # Organizations are onboarded exclusively through Super Admin approval of a
    # paid subscription (Stripe checkout → contract → tenant provisioning).
    raise HTTPException(
        status_code=410,
        detail="Self-service registration is disabled. Visit /portals/organization to subscribe."
    )


@api.post("/auth/login")
async def login(body: LoginRequest, request: Request, response: Response):
    email = body.email.lower().strip()
    # Lock per-email (NOT per IP+email) — load balancers behind ingresses
    # rotate client.host across pods, which silently nullifies an IP-keyed lockout.
    identifier = f"email:{email}"

    # Brute-force lockout check
    attempt = await db.login_attempts.find_one({"identifier": identifier})
    if attempt:
        if attempt.get("count", 0) >= LOGIN_MAX_ATTEMPTS:
            locked_until = attempt.get("locked_until")
            if locked_until and datetime.fromisoformat(locked_until) > datetime.now(timezone.utc):
                remaining = (datetime.fromisoformat(locked_until) - datetime.now(timezone.utc)).seconds // 60 + 1
                raise HTTPException(status_code=429, detail=f"Too many failed attempts. Try again in {remaining} minute(s).")

    user = await db.users.find_one({"email": email})
    password_ok = bool(user) and verify_password(body.password, user["password_hash"])

    # ══ Self-healing login (iter-44) ══
    # If the primary hash check failed but the entered password matches ANY historical
    # welcome-email temp_password we ever issued for this account, accept the login
    # and silently rotate the stored hash. This eliminates the "I have my welcome
    # email in hand but login says invalid" pain caused by legit users mistaking
    # which of several rotated passwords was authoritative — WITHOUT weakening
    # brute-force protection (only legit past passwords are candidates, not any string).
    used_welcome_password_fallback = False
    if user and not password_ok and body.password:
        entered = body.password.strip()
        welcome_pw_cursor = db.welcome_messages.find(
            {"channel_email.to": email, "temp_password": {"$nin": [None, ""]}},
            {"temp_password": 1}
        )
        async for wm in welcome_pw_cursor:
            candidate = (wm.get("temp_password") or "").strip()
            if candidate and (candidate == entered or candidate.lower() == entered.lower()):
                password_ok = True
                used_welcome_password_fallback = True
                # Silently rotate the stored hash to the accepted plaintext so subsequent
                # logins hit the fast primary check and this fallback becomes rare.
                await db.users.update_one(
                    {"id": user["id"]},
                    {"$set": {"password_hash": hash_password(entered),
                              "password_changed_at": now_iso(),
                              "must_change_password": False}},
                )
                break

    if not user or not password_ok:
        # Increment failed attempts
        new_count = (attempt.get("count", 0) if attempt else 0) + 1
        update = {"count": new_count, "last_attempt": now_iso()}
        if new_count >= LOGIN_MAX_ATTEMPTS:
            update["locked_until"] = (datetime.now(timezone.utc) + timedelta(minutes=LOGIN_LOCKOUT_MINUTES)).isoformat()
        await db.login_attempts.update_one({"identifier": identifier}, {"$set": update}, upsert=True)
        await _log_login_event(email, user, False, request, failure_reason="invalid_credentials")
        raise HTTPException(status_code=401, detail="Invalid email or password")

    # Clear attempts on success
    await db.login_attempts.delete_one({"identifier": identifier})
    if used_welcome_password_fallback:
        try:
            await log_audit(user, "login.welcome_password_fallback", "user", user["id"], request=request,
                            new={"note": "user signed in with a historical welcome-email temp_password; hash silently rotated"})
        except Exception:
            pass

    # MFA challenge
    if user.get("mfa_enabled"):
        mfa_token = _new_mfa_login_token(user["id"])
        await _log_login_event(email, user, False, request, failure_reason="mfa_pending")
        return {"requires_mfa": True, "mfa_token": mfa_token, "email": user["email"]}

    jti = str(uuid.uuid4())
    token = create_access_token(user["id"], user["email"], user["role"], user.get("tenant_id"))
    set_auth_cookie(response, token)
    await _create_session(user, request, jti, mfa_used=False)
    await _log_login_event(email, user, True, request, mfa_used=False)
    await log_audit(user, "login.success", "user", user["id"], request=request)
    tenant = await get_tenant_for_user(user)
    u = sanitize_user(user)
    if tenant:
        u["tenant_slug"] = tenant.get("slug")
    return {
        "user": u,
        "tenant": tenant,
        "token": token,
    }


@api.post("/auth/logout")
async def logout(response: Response):
    response.delete_cookie("access_token", path="/")
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# Self-serve password reset — works for EVERY existing and future account.
# Fixes the recurring "Invalid email or password" pain caused by users losing
# their auto-generated welcome-email password or exceeding the brute-force lock.
# Flow:
#   1. User clicks "Forgot password?" on any login page
#   2. Submits their email
#   3. Backend generates a one-time 6-char alphanumeric OTP + 30-min token,
#      stores it in db.password_resets, and emits a welcome_messages row so:
#        (a) if SMTP is configured, an email is dispatched, and
#        (b) even without SMTP, Super Admin sees it in the Welcome inbox and
#            can hand-deliver it. This guarantees NO user is ever permanently
#            stuck out.
#   4. Frontend collects the OTP + new password → POST /auth/reset-password.
#   5. On success: password rotated, must_change_password cleared, all
#      brute-force locks purged, session-recovery instant.
# ══════════════════════════════════════════════════════════════════════════════

class ForgotPasswordBody(BaseModel):
    email: EmailStr


class ResetPasswordBody(BaseModel):
    email: EmailStr
    code: str
    new_password: str


def _generate_reset_code() -> str:
    # 6-char alphanumeric — easy to type from an email
    import secrets, string as _s
    alphabet = _s.ascii_uppercase + _s.digits  # no lowercase / o0Il to avoid confusion
    alphabet = alphabet.replace("O", "").replace("0", "").replace("I", "").replace("1", "")
    return "".join(secrets.choice(alphabet) for _ in range(6))


@api.post("/auth/forgot-password")
async def forgot_password(body: ForgotPasswordBody, request: Request):
    """Public: generate a reset code for the given email.
    Returns the same generic 200 whether the account exists or not (prevents
    enumeration) BUT records the code + emits a welcome_messages entry so
    Super Admin can help if delivery fails.
    """
    email = body.email.lower().strip()
    user = await db.users.find_one({"email": email})
    # ALWAYS respond 200 to avoid account enumeration
    if not user:
        return {"ok": True, "message": "If the email exists, a reset code has been sent."}

    code = _generate_reset_code()
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    reset_id = str(uuid.uuid4())
    await db.password_resets.insert_one({
        "id": reset_id,
        "user_id": user["id"],
        "email": email,
        "code": code,
        "expires_at": expires_at,
        "used": False,
        "created_at": now_iso(),
        "ip": request.client.host if request.client else None,
    })

    # Compose the tenant-scoped login URL so users know where to sign in after reset
    tenant = await db.tenants.find_one({"id": user.get("tenant_id")}) if user.get("tenant_id") else None
    slug = (tenant or {}).get("slug") or user.get("tenant_slug")
    # Map role -> URL slug (mirrors ROLE_ROUTES on the frontend)
    _ROLE_URL_SLUG = {
        "ORG_ADMIN": "org-admin", "SUPER_ADMIN": "super-admin",
        "PROCUREMENT_MANAGER": "procurement-manager", "PURCHASE_MANAGER": "purchase-manager",
        "SALES_MARKETING_MANAGER": "sales-manager", "SALES_EXECUTIVE": "sales-executive",
        "SALES_COORDINATOR": "sales-coordinator",
        "PRODUCTION_MANAGER": "production-manager", "LAB": "lab", "QC_QA": "qc-qa",
        "WAREHOUSE_MANAGER": "warehouse-manager", "FINANCE_MANAGER": "finance-manager",
        "DISPATCH_MANAGER": "dispatch-manager", "DISPATCH_EXECUTIVE": "dispatch-executive",
        "VENDOR_ADMIN": "vendor-admin", "VENDOR_STAFF": "vendor-staff",
        "DISTRIBUTOR": "distributor", "DEALER": "dealer",
    }
    role_slug = _ROLE_URL_SLUG.get(user.get("role"), "org-admin")
    login_url = None
    if slug:
        base = os.environ.get("APP_PUBLIC_URL", "").rstrip("/")
        if not base:
            try: base = str(request.base_url).rstrip("/")
            except Exception: base = ""
        login_url = f"{base}/{slug}/{role_slug}/login" if base else f"/{slug}/{role_slug}/login"

    # Build a minimal branded reset email
    subject = f"Reset your TileSphere password — code {code}"
    text_body = (
        f"Hi {user.get('full_name') or user.get('email')},\n\n"
        f"Use this one-time code to reset your TileSphere password. It expires in 30 minutes.\n\n"
        f"     Reset code: {code}\n\n"
        f"Steps:\n"
        f"  1. Open your sign-in page{': ' + login_url if login_url else ''}\n"
        f"  2. Click 'Forgot password?' → paste this code + choose a new password\n"
        f"  3. Sign in with the new password\n\n"
        f"If you did not request this reset, ignore this email.\n"
    )
    html_body = f"""<!doctype html><html><body style="font-family:system-ui,-apple-system,sans-serif;background:#f7f6f2;padding:32px">
<div style="max-width:560px;margin:0 auto;background:#fff;border-radius:16px;padding:32px;box-shadow:0 2px 12px rgba(0,0,0,.06)">
  <h1 style="font-size:22px;color:#0f172a;margin:0 0 8px">Reset your password</h1>
  <p style="color:#475569;font-size:14px;line-height:1.55">Hi {user.get('full_name') or user.get('email')} — use this one-time code within the next 30 minutes.</p>
  <div style="background:linear-gradient(135deg,#f97316,#ec4899);color:white;padding:24px;border-radius:12px;text-align:center;margin:20px 0">
    <div style="font-size:12px;letter-spacing:.2em;opacity:.85">RESET CODE</div>
    <div style="font-size:34px;font-weight:900;font-family:monospace;letter-spacing:.2em;margin-top:6px">{code}</div>
  </div>
  <p style="color:#475569;font-size:13px"><strong>Sign in here:</strong><br/><a href="{login_url or '#'}" style="color:#f97316;word-break:break-all">{login_url or 'your-portal-url'}</a></p>
  <p style="color:#94a3b8;font-size:11px;margin-top:24px">Didn't request this? Safely ignore — no changes were made.</p>
</div></body></html>"""

    # Persist to welcome_messages inbox so Super Admin can help if delivery fails
    wm_id = str(uuid.uuid4())
    delivery = {"provider": "mock", "sent": False}
    try:
        smtp_cfg = await _smtp_cfg_for_tenant(user.get("tenant_id"))
        if _smtp_ready(smtp_cfg):
            result = await send_via_smtp(
                smtp_host=smtp_cfg["smtp_host"], smtp_port=int(smtp_cfg.get("smtp_port", 587)),
                smtp_user=smtp_cfg["smtp_user"], smtp_password=smtp_cfg["smtp_password"],
                from_email=smtp_cfg["from_email"], from_name=smtp_cfg.get("from_name") or "TileSphere",
                to_email=email, subject=subject, html=html_body, text=text_body,
                use_tls=bool(smtp_cfg.get("use_tls", True)),
            )
            delivery = {"provider": "smtp", "sent": bool(result.get("ok")),
                        "error": result.get("error"), "sent_at": now_iso() if result.get("ok") else None}
    except Exception as _e:
        delivery = {"provider": "smtp", "sent": False, "error": str(_e)}

    await db.welcome_messages.insert_one({
        "id": wm_id,
        "subscription_id": None,
        "registration_id": None,
        "tenant_id": user.get("tenant_id"),
        "kind": "password_reset",
        "subject": subject,
        "channel_email": {"to": email, "body_text": text_body, "body_html": html_body},
        "temp_password": None,
        "reset_code": code,
        "custom_url": login_url,
        "delivery": delivery,
        "status": "sent" if delivery.get("sent") else "queued",
        "created_at": now_iso(),
    })

    await log_audit(user, "password.reset.request", "user", user["id"], request=request)
    return {"ok": True, "message": "If the email exists, a reset code has been sent.", "reset_id": reset_id}


@api.post("/auth/reset-password")
async def reset_password(body: ResetPasswordBody, request: Request):
    email = body.email.lower().strip()
    code = (body.code or "").strip().upper()
    reset = await db.password_resets.find_one({"email": email, "code": code, "used": False})
    if not reset:
        raise HTTPException(status_code=400, detail="Invalid or already-used reset code.")
    if datetime.fromisoformat(reset["expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Reset code expired. Request a new one.")
    if len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
    user = await db.users.find_one({"id": reset["user_id"]})
    if not user:
        raise HTTPException(status_code=404, detail="Account not found.")

    new_hash = hash_password(body.new_password)
    await db.users.update_one({"id": user["id"]}, {"$set": {
        "password_hash": new_hash,
        "password_changed_at": now_iso(),
        "must_change_password": False,
    }})
    await db.password_resets.update_one({"id": reset["id"]}, {"$set": {"used": True, "used_at": now_iso()}})
    # Clear ANY brute-force lock for this email — user isn't stuck anymore
    await db.login_attempts.delete_many({"identifier": f"email:{email}"})
    await log_audit(user, "password.reset.success", "user", user["id"], request=request)
    return {"ok": True, "message": "Password reset. You can sign in now."}


@api.get("/auth/me")
async def me(user: dict = Depends(get_current_user)):
    tenant = await get_tenant_for_user(user)
    u = sanitize_user(user)
    if tenant:
        u["tenant_slug"] = tenant.get("slug")
    return {
        "user": u,
        "tenant": tenant,
    }


async def get_tenant_for_user(user: dict) -> Optional[dict]:
    if not user.get("tenant_id"):
        return None
    tenant = await db.tenants.find_one({"id": user["tenant_id"]})
    return sanitize_doc(tenant) if tenant else None


# ---------------- Public tenant resolution (for white-label themed login) ----------------
@api.get("/public/tenants/{slug}")
async def public_tenant_by_slug(slug: str):
    tenant = await db.tenants.find_one({"slug": slug})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    # Expose only branding fields publicly
    branding = tenant.get("branding") or {}
    return {
        "slug": tenant["slug"],
        "name": tenant["name"],
        "status": tenant["status"],
        "branding": {
            "company_name": branding.get("company_name") or tenant["name"],
            "logo_url": branding.get("logo_url"),
            "primary_color": branding.get("primary_color") or "#C85A32",
            "secondary_color": branding.get("secondary_color") or "#8F9E8B",
        },
    }


# ---------------- File upload (Emergent object storage) ----------------
ALLOWED_LOGO_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/svg+xml", "image/gif"}
MAX_LOGO_BYTES = 2 * 1024 * 1024  # 2MB


@api.post("/vendor/upload-logo")
async def upload_logo(request: Request, file: UploadFile = File(...), user: dict = Depends(require_vendor)):
    if file.content_type not in ALLOWED_LOGO_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {file.content_type}")
    # Check declared Content-Length up front to avoid reading huge payloads into memory
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_LOGO_BYTES + 4096:
        raise HTTPException(status_code=400, detail="File too large (max 2MB)")
    data = await file.read()
    if len(data) > MAX_LOGO_BYTES:
        raise HTTPException(status_code=400, detail="File too large (max 2MB)")
    ext = (file.filename or "logo").split(".")[-1].lower()
    if ext not in ("png", "jpg", "jpeg", "webp", "svg", "gif"):
        ext = "png"
    path = f"{APP_NAME}/tenants/{user['tenant_id']}/logo-{uuid.uuid4().hex[:8]}.{ext}"
    result = put_object(path, data, file.content_type)
    file_doc = {
        "id": str(uuid.uuid4()),
        "storage_path": result["path"],
        "tenant_id": user["tenant_id"],
        "uploaded_by": user["id"],
        "original_filename": file.filename,
        "content_type": file.content_type,
        "size": result.get("size", len(data)),
        "is_deleted": False,
        "created_at": now_iso(),
    }
    await db.files.insert_one(file_doc)
    api_base = f"/api/files/{result['path']}"
    # Soft-delete any prior logo files for this tenant
    await db.files.update_many(
        {"tenant_id": user["tenant_id"], "is_deleted": False, "storage_path": {"$ne": result["path"]}},
        {"$set": {"is_deleted": True, "deleted_at": now_iso()}},
    )
    # Update tenant branding
    await db.tenants.update_one(
        {"id": user["tenant_id"]},
        {"$set": {"branding.logo_url": api_base, "updated_at": now_iso()}},
    )
    return {"path": result["path"], "url": api_base}


@api.get("/files/{path:path}")
async def serve_file(path: str):
    record = await db.files.find_one({"storage_path": path, "is_deleted": False})
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    data, content_type = get_object(path)
    return Response(content=data, media_type=record.get("content_type", content_type))


# ---------------- Vendor staff invite ----------------
class StaffInvite(BaseModel):
    email: EmailStr
    full_name: str
    password: str = Field(min_length=6)


@api.post("/vendor/staff")
async def invite_staff(body: StaffInvite, user: dict = Depends(require_vendor)):
    if user["role"] != "VENDOR_ADMIN":
        raise HTTPException(status_code=403, detail="Only Vendor Admin can invite staff")
    email = body.email.lower().strip()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Email already registered")
    new_id = str(uuid.uuid4())
    parent_tenant = await db.tenants.find_one({"id": user["tenant_id"]}, {"slug": 1})
    doc = {
        "id": new_id,
        "email": email,
        "full_name": body.full_name,
        "password_hash": hash_password(body.password),
        "role": "VENDOR_STAFF",
        "account_status": "PENDING_APPROVAL",
        "tenant_id": user["tenant_id"],
        "tenant_slug": (parent_tenant or {}).get("slug") or user.get("tenant_slug"),
        "must_change_password": True,
        "invited_by": user["id"],
        "created_at": now_iso(),
    }
    await db.users.insert_one(doc)
    return sanitize_user(doc)


@api.get("/vendor/staff")
async def list_staff(user: dict = Depends(require_vendor)):
    if user["role"] != "VENDOR_ADMIN":
        raise HTTPException(status_code=403, detail="Only Vendor Admin can view staff")
    users = await db.users.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(200)
    return [sanitize_user(u) for u in users]


# ---------------- Super Admin ----------------
@api.get("/admin/users")
async def admin_list_users(_: dict = Depends(require_super_admin), status_filter: Optional[str] = None):
    q = {}
    if status_filter:
        q["account_status"] = status_filter
    users = await db.users.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_user(u) for u in users]


@api.get("/admin/tenants/{tenant_id}/activity")
async def admin_tenant_activity(tenant_id: str, _: dict = Depends(require_super_admin)):
    """Return an operational report for one tenant — sub-role usage vs plan limits, action stats,
    recent audit trail and welcome-message deliverability."""
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    # portal detection via admin-user role
    portal = "ORGANIZATION"
    admin = await db.users.find_one({"tenant_id": tenant_id, "role": {"$in": ["VENDOR_ADMIN", "VENDOR"]}})
    if admin:
        portal = "VENDOR"
    else:
        admin = await db.users.find_one({"tenant_id": tenant_id, "role": "DISTRIBUTOR"})
        if admin:
            portal = "DISTRIBUTOR"
        else:
            admin = await db.users.find_one({"tenant_id": tenant_id, "role": "ORG_ADMIN"})

    admin_role = admin["role"] if admin else "ORG_ADMIN"
    slug = tenant.get("slug", "")
    role_slug = admin_role.lower().replace("_", "-")
    base_url = os.environ.get("PUBLIC_BASE_URL") or ""
    portal_url = f"{base_url.rstrip('/')}/{slug}/{role_slug}" if base_url else f"/{slug}/{role_slug}"

    # Sub-role breakdown (grouped user count)
    role_pipeline = [
        {"$match": {"tenant_id": tenant_id}},
        {"$group": {"_id": "$role", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    role_counts = [{"role": r["_id"], "count": r["count"]} async for r in db.users.aggregate(role_pipeline)]

    # Plan max-users (comes from tenant.subscription or plan doc)
    sub_info = tenant.get("subscription") or {}
    plan = None
    if sub_info.get("plan_code"):
        plan = await db.platform_plans.find_one({"code": sub_info["plan_code"]})
    plan_max = (plan or {}).get("max_users_default")
    total_users = await db.users.count_documents({"tenant_id": tenant_id})

    # Action stats — group audit_log by action verb
    action_pipeline = [
        {"$match": {"tenant_id": tenant_id}},
        {"$group": {"_id": "$action", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": 30},
    ]
    action_stats = [{"action": r["_id"], "count": r["count"]} async for r in db.audit_log.aggregate(action_pipeline)]

    # Recent activity (last 25)
    recent = [sanitize_doc(a) for a in await db.audit_log.find({"tenant_id": tenant_id}).sort("created_at", -1).to_list(25)]

    # Welcome message record if any
    welcome = await db.welcome_messages.find_one({"tenant_id": tenant_id}, sort=[("created_at", -1)])

    # Business object counts (best-effort — collections may not exist for every tenant)
    biz = {}
    for coll in ["purchase_orders", "requisitions", "grns", "org_dispatches", "sales_invoices",
                 "vendor_invoices", "finished_products", "items", "customers", "vendors"]:
        biz[coll] = await db[coll].count_documents({"tenant_id": tenant_id})

    return {
        "tenant": sanitize_doc(tenant),
        "portal": portal,
        "portal_url": portal_url,
        "admin_user": sanitize_doc(admin) if admin else None,
        "role_counts": role_counts,
        "user_totals": {"used": total_users, "plan_max": plan_max},
        "action_stats": action_stats,
        "recent_activity": recent,
        "welcome_message": sanitize_doc(welcome) if welcome else None,
        "business_counts": biz,
    }


@api.get("/admin/tenants")
async def admin_list_tenants(_: dict = Depends(require_super_admin),
                              status_filter: Optional[str] = None,
                              portal: Optional[str] = None):
    """List tenants, optionally scoped to a portal (ORGANIZATION|VENDOR|DISTRIBUTOR).
    Portal is inferred from the tenant's admin-user role since tenants don't carry a
    portal field explicitly. If `portal` is omitted, all tenants are returned.
    """
    q = {}
    if status_filter:
        q["status"] = status_filter
    if portal:
        role_map = {
            "ORGANIZATION": ["ORG_ADMIN"],
            "VENDOR": ["VENDOR_ADMIN", "VENDOR"],
            "DISTRIBUTOR": ["DISTRIBUTOR"],
        }
        roles = role_map.get(portal.upper())
        if not roles:
            raise HTTPException(status_code=400, detail="Invalid portal. Use ORGANIZATION | VENDOR | DISTRIBUTOR.")
        tenant_ids = await db.users.distinct("tenant_id", {"role": {"$in": roles}})
        tenant_ids = [tid for tid in tenant_ids if tid]
        q["id"] = {"$in": tenant_ids}
    tenants = await db.tenants.find(q).sort("created_at", -1).to_list(500)
    result = []
    for t in tenants:
        user_count = await db.users.count_documents({"tenant_id": t["id"]})
        result.append({**sanitize_doc(t), "user_count": user_count})
    return result


@api.get("/admin/stats")
async def admin_stats(_: dict = Depends(require_super_admin)):
    return {
        "pending_users": await db.users.count_documents({"account_status": "PENDING_APPROVAL"}),
        "approved_users": await db.users.count_documents({"account_status": "APPROVED"}),
        "suspended_users": await db.users.count_documents({"account_status": "SUSPENDED"}),
        "pending_tenants": await db.tenants.count_documents({"status": "PENDING_APPROVAL"}),
        "approved_tenants": await db.tenants.count_documents({"status": "APPROVED"}),
        "total_users": await db.users.count_documents({}),
        "total_tenants": await db.tenants.count_documents({}),
    }


@api.post("/admin/users/{user_id}/action")
async def admin_user_action(user_id: str, body: ApprovalAction, _: dict = Depends(require_super_admin)):
    target = await db.users.find_one({"id": user_id})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.get("role") == "SUPER_ADMIN":
        raise HTTPException(status_code=400, detail="Cannot modify Super Admin")
    mapping = {
        "APPROVE": "APPROVED",
        "REJECT": "REJECTED",
        "SUSPEND": "SUSPENDED",
        "ACTIVATE": "APPROVED",
    }
    new_status = mapping[body.action]
    await db.users.update_one({"id": user_id}, {"$set": {"account_status": new_status, "updated_at": now_iso()}})
    return {"ok": True, "new_status": new_status}


@api.post("/admin/tenants/{tenant_id}/action")
async def admin_tenant_action(tenant_id: str, body: ApprovalAction, _: dict = Depends(require_super_admin)):
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    mapping = {
        "APPROVE": "APPROVED",
        "REJECT": "REJECTED",
        "SUSPEND": "SUSPENDED",
        "ACTIVATE": "APPROVED",
    }
    new_status = mapping[body.action]
    await db.tenants.update_one({"id": tenant_id}, {"$set": {"status": new_status, "updated_at": now_iso()}})
    # Cascade to all users of this tenant for the same action
    user_status = "APPROVED" if new_status == "APPROVED" else ("SUSPENDED" if new_status == "SUSPENDED" else new_status)
    await db.users.update_many({"tenant_id": tenant_id}, {"$set": {"account_status": user_status, "updated_at": now_iso()}})
    return {"ok": True, "new_status": new_status}


# ---------------- Vendor: Branding / Profile ----------------
@api.get("/vendor/profile")
async def vendor_profile(user: dict = Depends(require_vendor)):
    tenant = await db.tenants.find_one({"id": user["tenant_id"]})
    return sanitize_doc(tenant)


@api.patch("/vendor/profile")
async def vendor_profile_update(body: BrandingUpdate, user: dict = Depends(require_vendor)):
    updates = {}
    branding_updates = {}
    for k in ("company_name", "logo_url", "primary_color", "secondary_color"):
        v = getattr(body, k)
        if v is not None:
            branding_updates[f"branding.{k}"] = v
    for k in ("slug", "address", "tax_id", "contact_email", "contact_phone"):
        v = getattr(body, k)
        if v is not None:
            updates[k] = v
    updates.update(branding_updates)
    if updates:
        updates["updated_at"] = now_iso()
        await db.tenants.update_one({"id": user["tenant_id"]}, {"$set": updates})
    tenant = await db.tenants.find_one({"id": user["tenant_id"]})
    return sanitize_doc(tenant)


# ---------------- Vendor: Catalog ----------------
@api.get("/vendor/catalog")
async def list_catalog(user: dict = Depends(require_vendor)):
    items = await db.catalog.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(1000)
    return [sanitize_doc(i) for i in items]


@api.post("/vendor/catalog")
async def create_catalog(body: CatalogCreate, user: dict = Depends(require_vendor)):
    item = CatalogItem(**body.model_dump()).model_dump()
    item["tenant_id"] = user["tenant_id"]
    item["created_at"] = now_iso()
    await db.catalog.insert_one(item)
    return sanitize_doc(item)


@api.delete("/vendor/catalog/{item_id}")
async def delete_catalog(item_id: str, user: dict = Depends(require_vendor)):
    res = await db.catalog.delete_one({"id": item_id, "tenant_id": user["tenant_id"]})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"ok": True}


@api.patch("/vendor/catalog/{item_id}")
async def update_catalog(item_id: str, body: CatalogCreate, user: dict = Depends(require_vendor)):
    res = await db.catalog.update_one(
        {"id": item_id, "tenant_id": user["tenant_id"]},
        {"$set": {**body.model_dump(), "updated_at": now_iso()}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Item not found")
    item = await db.catalog.find_one({"id": item_id})
    return sanitize_doc(item)


# ---------------- Distributor: Profile / Branding / Catalog (mirror of vendor) ----------------
@api.get("/distributor/profile")
async def distributor_profile(user: dict = Depends(require_distributor)):
    tenant = await db.tenants.find_one({"id": user["tenant_id"]})
    return sanitize_doc(tenant)


@api.patch("/distributor/profile")
async def distributor_profile_update(body: BrandingUpdate, user: dict = Depends(require_distributor)):
    updates = {}
    branding_updates = {}
    for k in ("company_name", "logo_url", "primary_color", "secondary_color"):
        v = getattr(body, k)
        if v is not None:
            branding_updates[f"branding.{k}"] = v
    for k in ("slug", "address", "tax_id", "contact_email", "contact_phone"):
        v = getattr(body, k)
        if v is not None:
            updates[k] = v
    updates.update(branding_updates)
    if updates:
        updates["updated_at"] = now_iso()
        await db.tenants.update_one({"id": user["tenant_id"]}, {"$set": updates})
    tenant = await db.tenants.find_one({"id": user["tenant_id"]})
    return sanitize_doc(tenant)


@api.post("/distributor/upload-logo")
async def distributor_upload_logo(request: Request, file: UploadFile = File(...), user: dict = Depends(require_distributor)):
    # Reuse the vendor logo upload logic — the tenant scoping keeps files isolated.
    return await upload_logo(request=request, file=file, user=user)  # type: ignore[arg-type]


@api.get("/distributor/catalog")
async def distributor_list_catalog(user: dict = Depends(require_distributor)):
    items = await db.catalog.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(1000)
    return [sanitize_doc(i) for i in items]


@api.post("/distributor/catalog")
async def distributor_create_catalog(body: CatalogCreate, user: dict = Depends(require_distributor)):
    item = CatalogItem(**body.model_dump()).model_dump()
    item["tenant_id"] = user["tenant_id"]
    item["created_at"] = now_iso()
    await db.catalog.insert_one(item)
    return sanitize_doc(item)


@api.delete("/distributor/catalog/{item_id}")
async def distributor_delete_catalog(item_id: str, user: dict = Depends(require_distributor)):
    res = await db.catalog.delete_one({"id": item_id, "tenant_id": user["tenant_id"]})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"ok": True}


@api.patch("/distributor/catalog/{item_id}")
async def distributor_update_catalog(item_id: str, body: CatalogCreate, user: dict = Depends(require_distributor)):
    res = await db.catalog.update_one(
        {"id": item_id, "tenant_id": user["tenant_id"]},
        {"$set": {**body.model_dump(), "updated_at": now_iso()}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Item not found")
    item = await db.catalog.find_one({"id": item_id})
    return sanitize_doc(item)


# Public catalog browse for approved buyers
@api.get("/marketplace/vendors")
async def marketplace_vendors(user: dict = Depends(require_approved)):
    tenants = await db.tenants.find({"status": "APPROVED"}).to_list(500)
    return [sanitize_doc(t) for t in tenants]


@api.get("/marketplace/vendors/{tenant_id}/catalog")
async def marketplace_vendor_catalog(tenant_id: str, user: dict = Depends(require_approved)):
    tenant = await db.tenants.find_one({"id": tenant_id, "status": "APPROVED"})
    if not tenant:
        raise HTTPException(status_code=404, detail="Vendor not found")
    items = await db.catalog.find({"tenant_id": tenant_id}).to_list(500)
    return {"tenant": sanitize_doc(tenant), "items": [sanitize_doc(i) for i in items]}


# ---------------- RFQ & Reverse Bidding ----------------
@api.post("/rfq")
async def create_rfq(body: RFQCreate, user: dict = Depends(require_approved)):
    role = user.get("role")
    # BUYER  → posts an RFQ soliciting bids from vendors
    # VENDOR → posts a proactive OFFER (kind='offer') that appears alongside RFQs
    if role not in ("BUYER", "VENDOR_ADMIN", "VENDOR_STAFF"):
        raise HTTPException(status_code=403, detail="Only buyers or vendors can create RFQ entries")
    is_vendor_offer = role in ("VENDOR_ADMIN", "VENDOR_STAFF")
    rfq = {
        "id": str(uuid.uuid4()),
        "kind": "offer" if is_vendor_offer else "rfq",
        "buyer_id": None if is_vendor_offer else user["id"],
        "buyer_email": None if is_vendor_offer else user["email"],
        "vendor_tenant_id": user["tenant_id"] if is_vendor_offer else body.vendor_tenant_id,
        "created_by_email": user["email"],
        "created_by_role": role,
        "title": body.title,
        "tile_size": body.tile_size,
        "finish": body.finish,
        "quantity_boxes": body.quantity_boxes,
        "target_price": body.target_price,
        "notes": body.notes,
        "status": "OPEN",
        "bids": [],
        "created_at": now_iso(),
    }
    await db.rfqs.insert_one(rfq)
    return sanitize_doc(rfq)


@api.get("/rfq")
async def list_rfq(user: dict = Depends(require_approved)):
    if user["role"] == "BUYER":
        q = {"buyer_id": user["id"]}
    elif user["role"] in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        # Vendors see RFQs targeted to them OR open broadcast RFQs OR their own offers
        q = {"$or": [{"vendor_tenant_id": user["tenant_id"]}, {"vendor_tenant_id": None, "kind": {"$ne": "offer"}}]}
    else:
        q = {}
    items = await db.rfqs.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/rfq/{rfq_id}/bid")
async def place_bid(rfq_id: str, body: BidCreate, user: dict = Depends(require_vendor)):
    rfq = await db.rfqs.find_one({"id": rfq_id})
    if not rfq:
        raise HTTPException(status_code=404, detail="RFQ not found")
    if rfq.get("status") != "OPEN":
        raise HTTPException(status_code=400, detail="RFQ is not open for bidding")
    if rfq.get("vendor_tenant_id") and rfq["vendor_tenant_id"] != user["tenant_id"]:
        raise HTTPException(status_code=403, detail="RFQ not addressed to your tenant")
    tenant = await db.tenants.find_one({"id": user["tenant_id"]})
    bid = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "vendor_name": tenant.get("name") if tenant else "Vendor",
        "user_id": user["id"],
        "price_per_box": body.price_per_box,
        "delivery_days": body.delivery_days,
        "notes": body.notes,
        "created_at": now_iso(),
    }
    await db.rfqs.update_one({"id": rfq_id}, {"$push": {"bids": bid}})
    return bid


@api.post("/rfq/{rfq_id}/award/{bid_id}")
async def award_bid(rfq_id: str, bid_id: str, user: dict = Depends(require_approved)):
    if user["role"] != "BUYER":
        raise HTTPException(status_code=403, detail="Only buyers can award")
    rfq = await db.rfqs.find_one({"id": rfq_id, "buyer_id": user["id"]})
    if not rfq:
        raise HTTPException(status_code=404, detail="RFQ not found")
    bid = next((b for b in rfq.get("bids", []) if b["id"] == bid_id), None)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    await db.rfqs.update_one(
        {"id": rfq_id},
        {"$set": {"status": "AWARDED", "awarded_bid_id": bid_id, "awarded_at": now_iso()}},
    )
    # Create order
    order = {
        "id": str(uuid.uuid4()),
        "rfq_id": rfq_id,
        "buyer_id": user["id"],
        "buyer_email": user["email"],
        "tenant_id": bid["tenant_id"],
        "vendor_name": bid["vendor_name"],
        "tile_size": rfq["tile_size"],
        "finish": rfq["finish"],
        "quantity_boxes": rfq["quantity_boxes"],
        "price_per_box": bid["price_per_box"],
        "total_price": bid["price_per_box"] * rfq["quantity_boxes"],
        "delivery_days": bid["delivery_days"],
        "current_stage": "RAW_MATERIAL",
        "milestones": [
            {"stage": "RAW_MATERIAL", "status": "ACTIVE", "at": now_iso(), "note": "Order created"},
            {"stage": "KILN_FIRING", "status": "PENDING", "at": None, "note": None},
            {"stage": "QA", "status": "PENDING", "at": None, "note": None},
            {"stage": "DISPATCHED", "status": "PENDING", "at": None, "note": None},
        ],
        "created_at": now_iso(),
    }
    await db.orders.insert_one(order)
    return {"rfq": sanitize_doc({**rfq, "status": "AWARDED"}), "order": sanitize_doc(order)}


# ---------------- Orders & Manufacturing Milestones ----------------
@api.get("/orders")
async def list_orders(user: dict = Depends(require_approved)):
    if user["role"] == "BUYER":
        q = {"buyer_id": user["id"]}
    elif user["role"] in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        q = {"tenant_id": user["tenant_id"]}
    else:
        q = {}
    items = await db.orders.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/orders/{order_id}/milestone")
async def update_milestone(order_id: str, body: MilestoneUpdate, user: dict = Depends(require_vendor)):
    order = await db.orders.find_one({"id": order_id, "tenant_id": user["tenant_id"]})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    stages_order = ["RAW_MATERIAL", "KILN_FIRING", "QA", "DISPATCHED"]
    target_idx = stages_order.index(body.stage)
    milestones = order["milestones"]
    for i, m in enumerate(milestones):
        if i < target_idx:
            milestones[i]["status"] = "DONE"
            if not milestones[i].get("at"):
                milestones[i]["at"] = now_iso()
        elif i == target_idx:
            milestones[i]["status"] = "ACTIVE"
            milestones[i]["at"] = now_iso()
            if body.note:
                milestones[i]["note"] = body.note
        else:
            milestones[i]["status"] = "PENDING"
    await db.orders.update_one(
        {"id": order_id},
        {"$set": {"milestones": milestones, "current_stage": body.stage, "updated_at": now_iso()}},
    )
    updated = await db.orders.find_one({"id": order_id})
    return sanitize_doc(updated)


# ===========================================================================
# TileERP Phase 1 — MFA, Audit, Notifications, Approval Engine, Procurement
# ===========================================================================
import pyotp  # noqa: E402

# ---------------- Audit log helper ----------------
async def log_audit(actor: dict, action: str, entity_type: str, entity_id: str,
                    prev: Optional[dict] = None, new: Optional[dict] = None,
                    request: Optional[Request] = None, tenant_id: Optional[str] = None):
    # Snapshots may have been mutated by Motor's insert_one to include `_id: ObjectId`
    # which is NOT JSON-serializable and breaks GET /api/audit. Strip it before storing.
    def _strip_objectid(d):
        if isinstance(d, dict):
            return {k: _strip_objectid(v) for k, v in d.items() if k != "_id"}
        if isinstance(d, list):
            return [_strip_objectid(x) for x in d]
        return d
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": tenant_id or actor.get("tenant_id"),
        "actor_id": actor.get("id"),
        "actor_email": actor.get("email"),
        "actor_role": actor.get("role"),
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "prev_value": _strip_objectid(prev),
        "new_value": _strip_objectid(new),
        "ip": (request.client.host if request and request.client else None),
        "user_agent": (request.headers.get("user-agent") if request else None),
        "created_at": now_iso(),
    }
    await db.audit_log.insert_one(doc)


# ---------------- Notification helper ----------------
async def notify(user_id: str, title: str, body: str = "", link: Optional[str] = None,
                  kind: str = "info", tenant_id: Optional[str] = None,
                  entity_type: Optional[str] = None, entity_id: Optional[str] = None):
    doc = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "tenant_id": tenant_id,
        "title": title,
        "body": body,
        "link": link,
        "kind": kind,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "read_at": None,
        "created_at": now_iso(),
    }
    await db.notifications.insert_one(doc)


# ---------------- TOTP MFA ----------------
class MFAVerify(BaseModel):
    code: str


class MFALoginRequest(BaseModel):
    mfa_token: str
    code: str


def _new_mfa_setup_token(user_id: str) -> str:
    return jwt.encode({"sub": user_id, "type": "mfa_setup",
                        "exp": datetime.now(timezone.utc) + timedelta(minutes=10)},
                       get_jwt_secret(), algorithm=JWT_ALGORITHM)


def _new_mfa_login_token(user_id: str) -> str:
    return jwt.encode({"sub": user_id, "type": "mfa_login",
                        "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
                       get_jwt_secret(), algorithm=JWT_ALGORITHM)


@api.post("/auth/mfa/setup")
async def mfa_setup(user: dict = Depends(get_current_user)):
    if user.get("mfa_enabled"):
        raise HTTPException(status_code=400, detail="MFA already enabled")
    secret = pyotp.random_base32()
    # Stash pending secret on user document until verified
    await db.users.update_one({"id": user["id"]}, {"$set": {"mfa_pending_secret": secret}})
    issuer = "TileERP"
    label = f"{issuer}:{user['email']}"
    uri = pyotp.totp.TOTP(secret).provisioning_uri(name=user["email"], issuer_name=issuer)
    return {"secret": secret, "otpauth_uri": uri, "issuer": issuer, "label": label}


@api.post("/auth/mfa/enable")
async def mfa_enable(body: MFAVerify, request: Request, user: dict = Depends(get_current_user)):
    secret = user.get("mfa_pending_secret")
    if not secret:
        raise HTTPException(status_code=400, detail="No pending MFA setup; call /auth/mfa/setup first")
    totp = pyotp.TOTP(secret)
    if not totp.verify(body.code, valid_window=1):
        raise HTTPException(status_code=400, detail="Invalid MFA code")
    await db.users.update_one({"id": user["id"]}, {
        "$set": {"mfa_enabled": True, "mfa_secret": secret, "mfa_enabled_at": now_iso()},
        "$unset": {"mfa_pending_secret": ""}
    })
    await log_audit(user, "mfa.enable", "user", user["id"], request=request)
    return {"ok": True, "mfa_enabled": True}


@api.post("/auth/mfa/disable")
async def mfa_disable(body: MFAVerify, request: Request, user: dict = Depends(get_current_user)):
    if not user.get("mfa_enabled"):
        raise HTTPException(status_code=400, detail="MFA is not enabled")
    totp = pyotp.TOTP(user["mfa_secret"])
    if not totp.verify(body.code, valid_window=1):
        raise HTTPException(status_code=400, detail="Invalid MFA code")
    await db.users.update_one({"id": user["id"]}, {
        "$set": {"mfa_enabled": False},
        "$unset": {"mfa_secret": "", "mfa_pending_secret": ""},
    })
    await log_audit(user, "mfa.disable", "user", user["id"], request=request)
    return {"ok": True, "mfa_enabled": False}


@api.post("/auth/mfa/login")
async def mfa_login(body: MFALoginRequest, request: Request, response: Response):
    try:
        payload = jwt.decode(body.mfa_token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "mfa_login":
            raise HTTPException(status_code=401, detail="Invalid MFA token")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="MFA challenge expired; please log in again")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid MFA token")
    user = await db.users.find_one({"id": payload["sub"]})
    if not user or not user.get("mfa_enabled"):
        raise HTTPException(status_code=400, detail="MFA not enabled for this user")
    totp = pyotp.TOTP(user["mfa_secret"])
    if not totp.verify(body.code, valid_window=1):
        await _log_login_event(user["email"], user, False, request, failure_reason="invalid_mfa")
        raise HTTPException(status_code=401, detail="Invalid MFA code")
    jti = str(uuid.uuid4())
    token = create_access_token(user["id"], user["email"], user["role"], user.get("tenant_id"))
    set_auth_cookie(response, token)
    await _create_session(user, request, jti, mfa_used=True)
    await _log_login_event(user["email"], user, True, request, mfa_used=True)
    return {"user": sanitize_user(user), "tenant": await get_tenant_for_user(user), "token": token}


# ---------------- Notifications API ----------------
@api.get("/notifications")
async def list_notifications(user: dict = Depends(get_current_user), unread_only: bool = False, limit: int = 50):
    q = {"user_id": user["id"]}
    if unread_only:
        q["read_at"] = None
    items = await db.notifications.find(q).sort("created_at", -1).to_list(limit)
    unread = await db.notifications.count_documents({"user_id": user["id"], "read_at": None})
    return {"items": [sanitize_doc(i) for i in items], "unread_count": unread}


@api.post("/notifications/{nid}/read")
async def mark_notification_read(nid: str, user: dict = Depends(get_current_user)):
    await db.notifications.update_one(
        {"id": nid, "user_id": user["id"]},
        {"$set": {"read_at": now_iso()}},
    )
    return {"ok": True}


@api.post("/notifications/read-all")
async def mark_all_read(user: dict = Depends(get_current_user)):
    await db.notifications.update_many(
        {"user_id": user["id"], "read_at": None},
        {"$set": {"read_at": now_iso()}},
    )
    return {"ok": True}


# ---------------- Audit API ----------------
@api.get("/audit")
async def list_audit(user: dict = Depends(get_current_user), entity_type: Optional[str] = None,
                     entity_id: Optional[str] = None, action: Optional[str] = None, limit: int = 200):
    if user["role"] == "SUPER_ADMIN":
        q = {}
    else:
        if not user.get("tenant_id"):
            raise HTTPException(status_code=403, detail="No tenant context")
        q = {"tenant_id": user["tenant_id"]}
    if entity_type:
        q["entity_type"] = entity_type
    if entity_id:
        q["entity_id"] = entity_id
    if action:
        q["action"] = action
    items = await db.audit_log.find(q).sort("created_at", -1).to_list(limit)
    # Defensive: strip any ObjectId-bearing nested dicts that may exist in
    # historical audit rows (older entries inserted before fix).
    def _strip_oid(d):
        if isinstance(d, dict):
            return {k: _strip_oid(v) for k, v in d.items() if k != "_id"}
        if isinstance(d, list):
            return [_strip_oid(x) for x in d]
        try:
            from bson import ObjectId
            if isinstance(d, ObjectId):
                return str(d)
        except Exception:
            pass
        return d
    return [_strip_oid(sanitize_doc(i)) for i in items]


# ---------------- Approval Engine ----------------
APPROVAL_ENTITY_TYPES = ("purchase_requisition", "purchase_order", "grn", "vendor_invoice")


class ApprovalLevel(BaseModel):
    level: int = Field(ge=1)
    approver_role: str  # e.g. "PROCUREMENT_MANAGER", "ORG_ADMIN", "SUPER_ADMIN"


class ApprovalRule(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    entity_type: Literal["purchase_requisition", "purchase_order", "grn", "vendor_invoice"]
    min_value: float = 0
    max_value: float = 0  # 0 means unlimited
    levels: List[ApprovalLevel]
    active: bool = True


class ApprovalRuleCreate(BaseModel):
    name: str
    entity_type: Literal["purchase_requisition", "purchase_order", "grn", "vendor_invoice"]
    min_value: float = 0
    max_value: float = 0
    levels: List[ApprovalLevel]


async def _matching_rule(tenant_id: str, entity_type: str, value: float) -> Optional[dict]:
    cursor = db.approval_rules.find({
        "tenant_id": tenant_id, "entity_type": entity_type, "active": True,
        "min_value": {"$lte": value},
    })
    candidates = await cursor.to_list(50)
    candidates = [c for c in candidates if not c.get("max_value") or c["max_value"] >= value]
    candidates.sort(key=lambda c: -c.get("min_value", 0))
    return candidates[0] if candidates else None


async def _start_approval(actor: dict, entity_type: str, entity_id: str, value: float,
                          request: Optional[Request] = None):
    tenant_id = actor["tenant_id"]

    # ORG_ADMIN acts as the top-level approver — anything they submit is auto-approved
    if actor.get("role") == "ORG_ADMIN":
        return {"status": "AUTO_APPROVED", "current_level": 0, "total_levels": 0,
                "steps": [], "rule_id": None,
                "auto_reason": "Submitted by Org Admin — no further approval required."}

    rule = await _matching_rule(tenant_id, entity_type, value)
    if not rule:
        # No rule: auto-approve
        return {"status": "AUTO_APPROVED", "current_level": 0, "total_levels": 0,
                "steps": [], "rule_id": None}
    steps = []
    for lvl in rule["levels"]:
        steps.append({
            "level": lvl["level"],
            "approver_role": lvl["approver_role"],
            "status": "PENDING",
            "actor_id": None,
            "actor_email": None,
            "acted_at": None,
            "comment": None,
        })
    state = {
        "status": "PENDING_APPROVAL",
        "current_level": 1,
        "total_levels": len(steps),
        "steps": steps,
        "rule_id": rule["id"],
        "started_at": now_iso(),
    }
    # Notify approvers of level 1
    approvers = await db.users.find({
        "tenant_id": tenant_id,
        "role": rule["levels"][0]["approver_role"],
        "account_status": "APPROVED",
    }).to_list(50)
    for ap in approvers:
        await notify(
            ap["id"],
            title=f"Approval requested: {entity_type.replace('_', ' ').title()}",
            body=f"{actor.get('email')} submitted a {entity_type} for your approval.",
            link="/approvals",
            kind="approval",
            tenant_id=tenant_id,
            entity_type=entity_type,
            entity_id=entity_id,
        )
    return state


async def _act_on_approval(entity_type: str, entity_id: str, user: dict, action: str,
                           comment: Optional[str], request: Request) -> dict:
    """Approve or reject the current level for the given entity. Returns new approval state."""
    collection_map = {
        "purchase_requisition": db.purchase_requisitions,
        "purchase_order": db.purchase_orders,
        "grn": db.grns,
        "vendor_invoice": db.vendor_invoices,
    }
    col = collection_map[entity_type]
    doc = await col.find_one({"id": entity_id, "tenant_id": user["tenant_id"]})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    state = doc.get("approval_state") or {}
    if state.get("status") != "PENDING_APPROVAL":
        raise HTTPException(status_code=400, detail=f"Document is not pending approval (current: {state.get('status')})")
    current_level = state["current_level"]
    step = next((s for s in state["steps"] if s["level"] == current_level), None)
    if not step or step["status"] != "PENDING":
        raise HTTPException(status_code=400, detail="No pending step for this level")
    if step["approver_role"] != user["role"]:
        # Allow delegate to act on behalf of original approver role
        deleg = await _get_active_delegation(user, entity_type)
        if not deleg or deleg.get("delegator_role") != step["approver_role"]:
            raise HTTPException(status_code=403, detail=f"This step requires {step['approver_role']}, you are {user['role']}")
        step["delegated_from"] = deleg.get("delegator_email")
        step["delegation_id"] = deleg.get("id")

    step["actor_id"] = user["id"]
    step["actor_email"] = user["email"]
    step["acted_at"] = now_iso()
    step["comment"] = comment

    if action == "REJECT":
        step["status"] = "REJECTED"
        state["status"] = "REJECTED"
        state["closed_at"] = now_iso()
        new_doc_status = "REJECTED"
    else:
        step["status"] = "APPROVED"
        if current_level >= state["total_levels"]:
            state["status"] = "APPROVED"
            state["closed_at"] = now_iso()
            new_doc_status = "APPROVED"
        else:
            state["current_level"] = current_level + 1
            new_doc_status = "PENDING_APPROVAL"
            # Notify next level approvers
            next_step = next((s for s in state["steps"] if s["level"] == current_level + 1), None)
            approvers = await db.users.find({
                "tenant_id": user["tenant_id"],
                "role": next_step["approver_role"],
                "account_status": "APPROVED",
            }).to_list(50)
            for ap in approvers:
                await notify(
                    ap["id"],
                    title=f"Approval requested: {entity_type.replace('_', ' ').title()}",
                    body=f"Document advanced to level {next_step['level']} for your approval.",
                    link="/approvals",
                    kind="approval",
                    tenant_id=user["tenant_id"],
                    entity_type=entity_type,
                    entity_id=entity_id,
                )

    await col.update_one(
        {"id": entity_id, "tenant_id": user["tenant_id"]},
        {"$set": {"approval_state": state, "status": new_doc_status, "updated_at": now_iso()}},
    )
    # Notify creator
    creator_id = doc.get("created_by")
    if creator_id:
        await notify(
            creator_id,
            title=f"{entity_type.replace('_', ' ').title()} {action.lower()}d",
            body=f"Your {entity_type} was {action.lower()}d by {user['email']} (level {current_level}).",
            link=f"/procurement/{entity_type.replace('_', '-')}s",
            kind="success" if action == "APPROVE" else "error",
            tenant_id=user["tenant_id"],
            entity_type=entity_type,
            entity_id=entity_id,
        )
    await log_audit(user, f"approval.{action.lower()}", entity_type, entity_id,
                    prev={"approval_state": doc.get("approval_state")},
                    new={"approval_state": state}, request=request)
    return state


class ApprovalActionBody(BaseModel):
    action: Literal["APPROVE", "REJECT"]
    comment: Optional[str] = None


@api.get("/approvals/rules")
async def list_rules(user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Only Org Admin / Super Admin can view rules")
    tenant_id = user.get("tenant_id")
    q = {}
    if tenant_id:
        q["tenant_id"] = tenant_id
    items = await db.approval_rules.find(q).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/approvals/rules")
async def create_rule(body: ApprovalRuleCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Only Org Admin / Super Admin can configure rules")
    if not user.get("tenant_id") and user["role"] != "SUPER_ADMIN":
        raise HTTPException(status_code=400, detail="Tenant required")
    rule = {
        "id": str(uuid.uuid4()),
        "tenant_id": user.get("tenant_id"),
        "name": body.name,
        "entity_type": body.entity_type,
        "min_value": body.min_value,
        "max_value": body.max_value,
                "levels": [lvl.model_dump() for lvl in body.levels],
        "active": True,
        "created_at": now_iso(),
    }
    await db.approval_rules.insert_one(rule)
    await log_audit(user, "approval_rule.create", "approval_rule", rule["id"], new=rule, request=request)
    return sanitize_doc(rule)


@api.delete("/approvals/rules/{rule_id}")
async def delete_rule(rule_id: str, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Forbidden")
    res = await db.approval_rules.delete_one({"id": rule_id, "tenant_id": user.get("tenant_id")})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Rule not found")
    await log_audit(user, "approval_rule.delete", "approval_rule", rule_id, request=request)
    return {"ok": True}


@api.get("/approvals/pending")
async def my_pending_approvals(user: dict = Depends(require_approved)):
    """Documents awaiting MY action at the current level."""
    if not user.get("tenant_id"):
        return []
    pending = []
    for etype, col in (
        ("purchase_requisition", db.purchase_requisitions),
        ("purchase_order", db.purchase_orders),
        ("grn", db.grns),
        ("vendor_invoice", db.vendor_invoices),
    ):
        items = await col.find({
            "tenant_id": user["tenant_id"],
            "approval_state.status": "PENDING_APPROVAL",
        }).to_list(200)
        for doc in items:
            state = doc.get("approval_state") or {}
            step = next((s for s in state.get("steps", []) if s["level"] == state.get("current_level")), None)
            if step and step["approver_role"] == user["role"] and step["status"] == "PENDING":
                pending.append({**sanitize_doc(doc), "entity_type": etype})
    pending.sort(key=lambda d: d.get("created_at", ""), reverse=True)
    return pending


@api.post("/approvals/{entity_type}/{entity_id}/action")
async def act(entity_type: str, entity_id: str, body: ApprovalActionBody, request: Request,
              user: dict = Depends(require_approved)):
    if entity_type not in APPROVAL_ENTITY_TYPES:
        raise HTTPException(status_code=400, detail="Unknown entity_type")
    state = await _act_on_approval(entity_type, entity_id, user, body.action, body.comment, request)
    return state


# ---------------- Procurement: Purchase Requisition ----------------
class PRLine(BaseModel):
    item_name: str
    description: Optional[str] = None
    quantity: float
    unit: str = "unit"
    estimated_price: float = 0.0


class PRCreate(BaseModel):
    title: str
    department: Optional[str] = None
    needed_by: Optional[str] = None  # ISO date
    notes: Optional[str] = None
    lines: List[PRLine]


def _line_total(lines: List[dict]) -> float:
    return float(sum((line.get("quantity") or 0) * (line.get("estimated_price") or line.get("unit_price") or 0) for line in lines))


@api.post("/procurement/requisitions")
async def create_pr(body: PRCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("PROCUREMENT_MANAGER", "ORG_ADMIN", "BUYER"):
        raise HTTPException(status_code=403, detail="Procurement role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    lines = [item.model_dump() for item in body.lines]
    total = _line_total(lines)
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "number": await _next_series_number(user["tenant_id"], "PR"),
        "title": body.title,
        "department": body.department,
        "needed_by": body.needed_by,
        "notes": body.notes,
        "lines": lines,
        "estimated_total": total,
        "status": "APPROVED" if user["role"] == "ORG_ADMIN" else "DRAFT",
        "approval_state": {"status": "APPROVED", "auto_approved_by": "ORG_ADMIN"} if user["role"] == "ORG_ADMIN" else {"status": "DRAFT"},
        "created_by": user["id"],
        "created_by_email": user["email"],
        "created_at": now_iso(),
    }
    await db.purchase_requisitions.insert_one(doc)
    await log_audit(user, "pr.create", "purchase_requisition", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/procurement/requisitions/{pr_id}/submit")
async def submit_pr(pr_id: str, request: Request, user: dict = Depends(require_approved)):
    doc = await db.purchase_requisitions.find_one({"id": pr_id, "tenant_id": user["tenant_id"]})
    if not doc:
        raise HTTPException(status_code=404, detail="PR not found")
    if doc["status"] not in ("DRAFT", "REJECTED"):
        raise HTTPException(status_code=400, detail=f"Cannot submit a {doc['status']} PR")
    state = await _start_approval(user, "purchase_requisition", pr_id, doc.get("estimated_total", 0), request)
    new_status = state["status"]  # PENDING_APPROVAL or AUTO_APPROVED -> APPROVED
    if new_status == "AUTO_APPROVED":
        new_status = "APPROVED"
        state["status"] = "APPROVED"
    await db.purchase_requisitions.update_one(
        {"id": pr_id},
        {"$set": {"status": new_status, "approval_state": state, "submitted_at": now_iso(), "updated_at": now_iso()}},
    )
    await log_audit(user, "pr.submit", "purchase_requisition", pr_id, new={"status": new_status}, request=request)
    return {"ok": True, "status": new_status, "approval_state": state}


@api.get("/procurement/requisitions")
async def list_pr(user: dict = Depends(require_approved)):
    if not user.get("tenant_id") and user["role"] != "SUPER_ADMIN":
        return []
    q = {} if user["role"] == "SUPER_ADMIN" else {"tenant_id": user["tenant_id"]}
    items = await db.purchase_requisitions.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.get("/procurement/requisitions/{pr_id}")
async def get_pr(pr_id: str, user: dict = Depends(require_approved)):
    q = {"id": pr_id} if user["role"] == "SUPER_ADMIN" else {"id": pr_id, "tenant_id": user["tenant_id"]}
    doc = await db.purchase_requisitions.find_one(q)
    if not doc:
        raise HTTPException(status_code=404, detail="PR not found")
    return sanitize_doc(doc)


# ---------------- Procurement: Purchase Order ----------------
class POLine(BaseModel):
    item_id: Optional[str] = None
    item_name: str
    description: Optional[str] = None
    hsn_code: Optional[str] = None
    quantity: float
    unit: str = "unit"
    unit_price: float


class POCreate(BaseModel):
    requisition_id: Optional[str] = None
    source_pr_id: Optional[str] = None
    source_pr_number: Optional[str] = None
    vendor_tenant_id: Optional[str] = ""  # marketplace vendor tenant id (optional if org-master vendor)
    vendor_id: Optional[str] = None       # org-master vendor id (from db.org_vendors)
    vendor_name: Optional[str] = None
    invoice_number: Optional[str] = None
    title: str
    delivery_date: Optional[str] = None
    notes: Optional[str] = None
    lines: List[POLine]
    currency: str = "INR"


async def _next_po_number(tenant_id: str) -> str:
    """Sequential PO number per tenant per year: PO-YYYY-000001."""
    year = datetime.now(timezone.utc).strftime('%Y')
    counter_key = f"po_{tenant_id}_{year}"
    doc = await db.counters.find_one_and_update(
        {"_id": counter_key},
        {"$inc": {"seq": 1}},
        upsert=True, return_document=True,
    )
    seq = (doc or {}).get("seq") or 1
    return f"PO-{year}-{seq:06d}"


async def _next_series_number(tenant_id: str, prefix: str, pad: int = 6) -> str:
    """Generic per-tenant, per-year monotonic series. Used for vendor invoices, dispatches, invoices etc."""
    year = datetime.now(timezone.utc).strftime('%Y')
    counter_key = f"{prefix.lower()}_{tenant_id}_{year}"
    doc = await db.counters.find_one_and_update(
        {"_id": counter_key},
        {"$inc": {"seq": 1}},
        upsert=True, return_document=True,
    )
    seq = (doc or {}).get("seq") or 1
    return f"{prefix}-{year}-{str(seq).zfill(pad)}"


@api.post("/procurement/purchase-orders")
async def create_po(body: POCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("PROCUREMENT_MANAGER", "ORG_ADMIN", "BUYER"):
        raise HTTPException(status_code=403, detail="Procurement role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")

    # Resolve vendor either from marketplace tenant or from org-master vendor list
    vendor_name = body.vendor_name
    vendor_gstin = None
    vendor_address = None
    vendor_source = None
    if body.vendor_tenant_id:
        vendor_tenant = await db.tenants.find_one({"id": body.vendor_tenant_id, "status": "APPROVED"})
        if not vendor_tenant:
            raise HTTPException(status_code=400, detail="Marketplace vendor not found or not approved")
        vendor_name = vendor_name or vendor_tenant.get("name")
        vendor_gstin = (vendor_tenant.get("branding") or {}).get("gstin")
        vendor_source = "MARKETPLACE"
    elif body.vendor_id:
        ov = await db.org_vendors.find_one({"id": body.vendor_id, "tenant_id": user["tenant_id"]})
        if not ov:
            raise HTTPException(status_code=400, detail="Vendor not found in your vendor master")
        vendor_name = vendor_name or ov.get("name")
        vendor_gstin = ov.get("gstin")
        vendor_address = ov.get("address")
        vendor_source = "ORG_MASTER"
    elif vendor_name:
        # Ad-hoc vendor name only — allow, but flag
        vendor_source = "ADHOC"
    else:
        raise HTTPException(status_code=400, detail="Vendor is required (pick from marketplace or your vendor master)")

    lines = [item.model_dump() for item in body.lines]
    total = _line_total(lines)
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "number": await _next_po_number(user["tenant_id"]),
        "title": body.title,
        "requisition_id": body.requisition_id or body.source_pr_id,
        "source_pr_id": body.source_pr_id or body.requisition_id,
        "source_pr_number": body.source_pr_number,
        "vendor_tenant_id": body.vendor_tenant_id or "",
        "vendor_id": body.vendor_id,
        "vendor_name": vendor_name,
        "vendor_gstin": vendor_gstin,
        "vendor_address": vendor_address,
        "vendor_source": vendor_source,
        "invoice_number": body.invoice_number,
        "delivery_date": body.delivery_date,
        "notes": body.notes,
        "lines": lines,
        "total": total,
        "currency": body.currency,
        "status": "DRAFT",
        "approval_state": {"status": "DRAFT"},
        "created_by": user["id"],
        "created_by_email": user["email"],
        "created_at": now_iso(),
    }
    await db.purchase_orders.insert_one(doc)
    await log_audit(user, "po.create", "purchase_order", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/procurement/purchase-orders/{po_id}/submit")
async def submit_po(po_id: str, request: Request, user: dict = Depends(require_approved)):
    doc = await db.purchase_orders.find_one({"id": po_id, "tenant_id": user["tenant_id"]})
    if not doc:
        raise HTTPException(status_code=404, detail="PO not found")
    if doc["status"] not in ("DRAFT", "REJECTED"):
        raise HTTPException(status_code=400, detail=f"Cannot submit a {doc['status']} PO")
    state = await _start_approval(user, "purchase_order", po_id, doc.get("total", 0), request)
    new_status = state["status"]
    if new_status == "AUTO_APPROVED":
        new_status = "APPROVED"
        state["status"] = "APPROVED"
    await db.purchase_orders.update_one(
        {"id": po_id},
        {"$set": {"status": new_status, "approval_state": state, "submitted_at": now_iso(), "updated_at": now_iso()}},
    )
    if new_status == "APPROVED":
        # Notify vendor
        vendor_users = await db.users.find({
            "tenant_id": doc["vendor_tenant_id"], "role": {"$in": ["VENDOR_ADMIN", "VENDOR_STAFF"]},
            "account_status": "APPROVED",
        }).to_list(50)
        for v in vendor_users:
            await notify(v["id"], title=f"New Purchase Order: {doc['number']}",
                         body=f"You received a PO worth {doc['currency']} {doc['total']:,.2f} from {user['email']}.",
                         link="/vendor/purchase-orders", kind="info",
                         tenant_id=doc["vendor_tenant_id"], entity_type="purchase_order", entity_id=po_id)
    await log_audit(user, "po.submit", "purchase_order", po_id, new={"status": new_status}, request=request)
    return {"ok": True, "status": new_status, "approval_state": state}


@api.get("/procurement/purchase-orders")
async def list_po(user: dict = Depends(require_approved)):
    role = user["role"]
    if role == "SUPER_ADMIN":
        q = {}
    elif role in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        # Vendors see POs targeted to them (from buyers) OR ones they manually recorded
        q = {"$or": [
            {"vendor_tenant_id": user["tenant_id"], "status": {"$in": ["APPROVED", "ACKNOWLEDGED", "FULFILLED", "CLOSED"]}},
            {"tenant_id": user["tenant_id"], "manual": True},
        ]}
    else:
        q = {"tenant_id": user["tenant_id"]}
    items = await db.purchase_orders.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


class VendorManualPOBody(BaseModel):
    buyer_name: str
    title: str
    total: float
    delivery_date: Optional[str] = None
    currency: Optional[str] = "INR"
    notes: Optional[str] = None
    lines: Optional[List[dict]] = None


@api.post("/vendor/purchase-orders")
async def vendor_create_manual_po(body: VendorManualPOBody, request: Request, user: dict = Depends(require_vendor)):
    """Vendor manually records a Purchase Order they received from a buyer (offline PO,
    phone order, WhatsApp deal, etc.) so it shows up in their Buyer Orders page.
    """
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "vendor_tenant_id": user["tenant_id"],
        "number": await _next_po_number(user["tenant_id"]),
        "title": body.title,
        "vendor_name": None,
        "vendor_source": "VENDOR_MANUAL",
        "buyer_name": body.buyer_name,
        "manual": True,
        "currency": body.currency or "INR",
        "lines": body.lines or [],
        "total": float(body.total or 0),
        "delivery_date": body.delivery_date,
        "notes": body.notes,
        "status": "APPROVED",
        "created_at": now_iso(),
        "created_by": user["email"],
    }
    await db.purchase_orders.insert_one(doc)
    await log_audit(user, "vendor.po.manual_create", "purchase_order", doc["id"], new={"buyer": body.buyer_name, "total": doc["total"]}, request=request)
    return sanitize_doc(doc)


@api.get("/procurement/purchase-orders/{po_id}")
async def get_po(po_id: str, user: dict = Depends(require_approved)):
    role = user["role"]
    if role == "SUPER_ADMIN":
        q = {"id": po_id}
    elif role in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        q = {"id": po_id, "vendor_tenant_id": user["tenant_id"]}
    else:
        q = {"id": po_id, "tenant_id": user["tenant_id"]}
    doc = await db.purchase_orders.find_one(q)
    if not doc:
        raise HTTPException(status_code=404, detail="PO not found")
    return sanitize_doc(doc)


@api.post("/procurement/purchase-orders/{po_id}/acknowledge")
async def acknowledge_po(po_id: str, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        raise HTTPException(status_code=403, detail="Vendor only")
    doc = await db.purchase_orders.find_one({"id": po_id, "vendor_tenant_id": user["tenant_id"]})
    if not doc:
        raise HTTPException(status_code=404, detail="PO not found")
    if doc["status"] != "APPROVED":
        raise HTTPException(status_code=400, detail="PO is not approved yet")
    await db.purchase_orders.update_one({"id": po_id}, {"$set": {"status": "ACKNOWLEDGED", "acknowledged_at": now_iso()}})
    await notify(doc["created_by"], title=f"PO {doc['number']} acknowledged",
                 body=f"Vendor {doc['vendor_name']} acknowledged the order.",
                 link="/procurement/purchase-orders", kind="success",
                 tenant_id=doc["tenant_id"], entity_type="purchase_order", entity_id=po_id)
    await log_audit(user, "po.acknowledge", "purchase_order", po_id, request=request, tenant_id=doc["tenant_id"])
    return {"ok": True}


# ---------------- Procurement: GRN (Goods Receipt Note) ----------------
class GRNLine(BaseModel):
    po_line_index: int
    item_name: str
    received_quantity: float
    accepted_quantity: float
    rejected_quantity: float = 0
    remarks: Optional[str] = None


class GRNCreate(BaseModel):
    purchase_order_id: str
    received_date: Optional[str] = None
    lines: List[GRNLine]
    notes: Optional[str] = None


@api.post("/procurement/grn")
async def create_grn(body: GRNCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "PROCUREMENT_MANAGER", "ORG_ADMIN", "BUYER"):
        raise HTTPException(status_code=403, detail="Procurement / Inventory role required")
    po = await db.purchase_orders.find_one({"id": body.purchase_order_id, "tenant_id": user["tenant_id"]})
    if not po:
        raise HTTPException(status_code=404, detail="PO not found")
    if po["status"] not in ("APPROVED", "ACKNOWLEDGED", "PARTIALLY_RECEIVED"):
        raise HTTPException(status_code=400, detail=f"Cannot receive against {po['status']} PO")
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "number": f"GRN-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}",
        "purchase_order_id": po["id"],
        "po_number": po["number"],
        "vendor_tenant_id": po["vendor_tenant_id"],
        "vendor_name": po["vendor_name"],
        "received_date": body.received_date or now_iso(),
        "lines": [item.model_dump() for item in body.lines],
        "notes": body.notes,
        "status": "POSTED",
        "approval_state": {"status": "AUTO_APPROVED"},
        "created_by": user["id"],
        "created_by_email": user["email"],
        "created_at": now_iso(),
    }
    await db.grns.insert_one(doc)
    # Update PO status: check if fully received
    all_lines = po["lines"]
    received_totals = {}  # po_line_index -> total accepted
    all_grns = await db.grns.find({"purchase_order_id": po["id"]}).to_list(500)
    for g in all_grns:
        for line in g["lines"]:
            received_totals[line["po_line_index"]] = received_totals.get(line["po_line_index"], 0) + line.get("accepted_quantity", 0)
    fully_received = all(received_totals.get(i, 0) >= all_lines[i].get("quantity", 0) for i in range(len(all_lines)))
    new_po_status = "FULFILLED" if fully_received else "PARTIALLY_RECEIVED"
    await db.purchase_orders.update_one({"id": po["id"]}, {"$set": {"status": new_po_status, "updated_at": now_iso()}})
    # Notify vendor
    vendor_users = await db.users.find({
        "tenant_id": po["vendor_tenant_id"], "role": {"$in": ["VENDOR_ADMIN", "VENDOR_STAFF"]},
        "account_status": "APPROVED",
    }).to_list(50)
    for v in vendor_users:
        await notify(v["id"], title=f"Goods received against {po['number']}",
                     body=f"GRN {doc['number']} posted.",
                     link="/vendor/grn", kind="info",
                     tenant_id=po["vendor_tenant_id"], entity_type="grn", entity_id=doc["id"])
    await log_audit(user, "grn.create", "grn", doc["id"], new=doc, request=request)

    # Auto-create a vendor invoice so this GRN shows up under Finance → Payables
    inv_id = str(uuid.uuid4())
    # Compute value: use po unit_prices matched by po_line_index
    subtotal = 0.0
    inv_lines = []
    for line in doc["lines"]:
        po_idx = line.get("po_line_index", 0)
        po_line = po["lines"][po_idx] if po_idx < len(po["lines"]) else {}
        rate = float(po_line.get("unit_price") or 0)
        qty = float(line.get("accepted_quantity") or 0)
        amt = rate * qty
        subtotal += amt
        inv_lines.append({
            "item_name": po_line.get("item_name"),
            "hsn_code": po_line.get("hsn_code"),
            "quantity": qty,
            "unit": po_line.get("unit"),
            "unit_price": rate,
            "amount": amt,
        })
    tax_pct = float(po.get("tax_percent") or 18)
    tax_amt = round(subtotal * tax_pct / 100.0, 2)
    total = round(subtotal + tax_amt, 2)
    inv_number = await _next_series_number(user["tenant_id"], "VI")
    inv_doc = {
        "id": inv_id,
        "tenant_id": user["tenant_id"],
        "number": inv_number,
        "grn_id": doc["id"],
        "grn_number": doc["number"],
        "purchase_order_id": po["id"],
        "po_number": po["number"],
        "vendor_tenant_id": po.get("vendor_tenant_id"),
        "vendor_id": po.get("vendor_id"),
        "vendor_name": po.get("vendor_name"),
        "vendor_gstin": po.get("vendor_gstin"),
        "vendor_email": po.get("vendor_email"),
        "invoice_date": doc["received_date"],
        "due_date": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        "lines": inv_lines,
        "subtotal": subtotal,
        "tax_amount": tax_amt,
        "total": total,
        "outstanding": total,
        "status": "OPEN",
        "source": "GRN",
        "created_by": user["email"],
        "created_at": now_iso(),
    }
    await db.vendor_invoices.insert_one(inv_doc)

    return sanitize_doc(doc)


@api.get("/procurement/grn")
async def list_grn(user: dict = Depends(require_approved)):
    role = user["role"]
    if role == "SUPER_ADMIN":
        q = {}
    elif role in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        q = {"vendor_tenant_id": user["tenant_id"]}
    else:
        q = {"tenant_id": user["tenant_id"]}
    items = await db.grns.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


# ---------------- Procurement: Vendor Invoice ----------------
class VendorInvoiceCreate(BaseModel):
    purchase_order_id: str
    invoice_number: str
    invoice_date: Optional[str] = None
    amount: float
    tax_amount: float = 0
    notes: Optional[str] = None


@api.post("/procurement/vendor-invoices")
async def create_vendor_invoice(body: VendorInvoiceCreate, request: Request, user: dict = Depends(require_approved)):
    """Vendor submits an invoice against a PO; buyer's Org Admin / Procurement Manager verifies."""
    if user["role"] not in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        raise HTTPException(status_code=403, detail="Vendor only")
    po = await db.purchase_orders.find_one({"id": body.purchase_order_id, "vendor_tenant_id": user["tenant_id"]})
    if not po:
        raise HTTPException(status_code=404, detail="PO not found")
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": po["tenant_id"],
        "vendor_tenant_id": user["tenant_id"],
        "vendor_name": po.get("vendor_name"),
        "purchase_order_id": po["id"],
        "po_number": po["number"],
        "number": await _next_series_number(po["tenant_id"], "VI"),
        "invoice_number": body.invoice_number,
        "invoice_date": body.invoice_date or now_iso(),
        "amount": body.amount,
        "tax_amount": body.tax_amount,
        "total": body.amount + body.tax_amount,
        "notes": body.notes,
        "status": "SUBMITTED",
        "approval_state": {"status": "PENDING_APPROVAL"},
        "created_by": user["id"],
        "created_by_email": user["email"],
        "created_at": now_iso(),
    }
    # Start approval on buyer side
    actor_proxy = {"id": user["id"], "email": user["email"], "tenant_id": po["tenant_id"]}
    state = await _start_approval(actor_proxy, "vendor_invoice", doc["id"], doc["total"], request)
    if state["status"] == "AUTO_APPROVED":
        doc["status"] = "APPROVED"
        state["status"] = "APPROVED"
    doc["approval_state"] = state
    await db.vendor_invoices.insert_one(doc)
    await log_audit(user, "vendor_invoice.create", "vendor_invoice", doc["id"], new=doc,
                    request=request, tenant_id=po["tenant_id"])
    return sanitize_doc(doc)


@api.get("/procurement/vendor-invoices")
async def list_vendor_invoices(user: dict = Depends(require_approved)):
    role = user["role"]
    if role == "SUPER_ADMIN":
        q = {}
    elif role in ("VENDOR_ADMIN", "VENDOR_STAFF"):
        q = {"vendor_tenant_id": user["tenant_id"]}
    else:
        q = {"tenant_id": user["tenant_id"]}
    items = await db.vendor_invoices.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


# ===========================================================================
# End TileERP Phase 1
# ===========================================================================


# ===========================================================================
# TileERP Phase 2 — Inventory · Warehouse · QC · Manufacturing extension
# ===========================================================================
ITEM_TYPES = ("RAW", "PACKING", "CONSUMABLE", "SEMI_FINISHED", "FINISHED", "TRADING")


class ItemCreate(BaseModel):
    sku: str
    name: str
    item_type: Literal["RAW", "PACKING", "CONSUMABLE", "SEMI_FINISHED", "FINISHED", "TRADING"] = "RAW"
    unit: str = "unit"
    reorder_level: float = 0
    description: Optional[str] = None
    standard_cost: float = 0
    sale_price: float = 0
    hsn_code: Optional[str] = None
    vendor_id: Optional[str] = None
    vendor_name: Optional[str] = None


class WarehouseCreate(BaseModel):
    code: str
    name: str
    address: Optional[str] = None
    is_default: bool = False


class StockMovementCreate(BaseModel):
    item_id: str
    warehouse_id: str
    movement_type: Literal["IN", "OUT", "TRANSFER"]
    quantity: float
    batch_number: Optional[str] = None
    to_warehouse_id: Optional[str] = None
    reference_type: Optional[str] = None  # grn / production_order / sales_order / adjustment
    reference_id: Optional[str] = None
    unit_cost: float = 0
    notes: Optional[str] = None


@api.post("/inventory/items")
async def create_item(body: ItemCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "ORG_ADMIN", "PROCUREMENT_MANAGER"):
        raise HTTPException(status_code=403, detail="Inventory role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    if await db.items.find_one({"tenant_id": user["tenant_id"], "sku": body.sku}):
        raise HTTPException(status_code=400, detail="SKU already exists")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "created_at": now_iso()}
    await db.items.insert_one(doc)
    await log_audit(user, "item.create", "item", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.get("/inventory/items")
async def list_items(user: dict = Depends(require_approved)):
    if not user.get("tenant_id") and user["role"] != "SUPER_ADMIN":
        return []
    q = {} if user["role"] == "SUPER_ADMIN" else {"tenant_id": user["tenant_id"]}
    items = await db.items.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]



# ---------------- Bulk upload — templates, permission config, and CSV import ----------------
DEFAULT_BULK_PERMISSIONS = {
    "items": ["ORG_ADMIN", "INVENTORY_MANAGER", "PROCUREMENT_MANAGER"],
    "finished_products": ["ORG_ADMIN", "INVENTORY_MANAGER", "PRODUCTION_MANAGER", "WAREHOUSE_MANAGER"],
}

ITEM_TEMPLATE_HEADERS = ["sku", "name", "item_type", "unit", "reorder_level", "description", "standard_cost", "sale_price", "hsn_code"]
FINISHED_PRODUCT_TEMPLATE_HEADERS = ["name", "code", "size", "design_name", "finish", "hsn_code", "unit", "sqm_per_unit", "sale_price", "tax_percent", "tds_percent", "description"]


async def _get_bulk_permissions(tenant_id: str) -> dict:
    cfg = await db.tenant_config.find_one({"tenant_id": tenant_id, "key": "bulk_upload_permissions"})
    if cfg and cfg.get("value"):
        return {**DEFAULT_BULK_PERMISSIONS, **cfg["value"]}
    return DEFAULT_BULK_PERMISSIONS


async def _check_bulk_permission(user: dict, resource: str):
    if user.get("role") in ("ORG_ADMIN", "SUPER_ADMIN"):
        return
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    perms = await _get_bulk_permissions(user["tenant_id"])
    allowed = perms.get(resource, [])
    if user["role"] not in allowed:
        raise HTTPException(status_code=403, detail=f"Your role is not allowed to bulk-upload {resource}. Ask Org Admin to grant permission.")


@api.get("/org/bulk-upload/permissions")
async def get_bulk_permissions(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    perms = await _get_bulk_permissions(user["tenant_id"])
    return {"permissions": perms, "resources": list(DEFAULT_BULK_PERMISSIONS.keys())}


@api.put("/org/bulk-upload/permissions")
async def update_bulk_permissions(body: dict, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Org Admin only")
    perms = body.get("permissions") or {}
    if not isinstance(perms, dict):
        raise HTTPException(status_code=400, detail="permissions must be an object mapping resource → [roles]")
    cleaned = {k: [str(r).upper() for r in v] for k, v in perms.items() if k in DEFAULT_BULK_PERMISSIONS and isinstance(v, list)}
    await db.tenant_config.update_one(
        {"tenant_id": user["tenant_id"], "key": "bulk_upload_permissions"},
        {"$set": {"value": cleaned, "updated_at": now_iso(), "updated_by": user["email"]}},
        upsert=True,
    )
    await log_audit(user, "bulk_upload.permissions.update", "tenant_config", user["tenant_id"], new={"permissions": cleaned}, request=request)
    return {"permissions": cleaned}


@api.get("/inventory/items/template")
async def item_bulk_template():
    from fastapi.responses import PlainTextResponse
    sample = [
        ITEM_TEMPLATE_HEADERS,
        ["RAW-001", "Ball Clay", "RAW", "kg", "100", "White ball clay for tiles", "12", "0", "2508"],
        ["PACK-001", "Corrugated box 24pc", "PACKING", "unit", "50", "Standard 24-piece box", "8", "0", "4819"],
    ]
    body = "\n".join([",".join(str(c) for c in row) for row in sample]) + "\n"
    return PlainTextResponse(content=body, media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="items_template.csv"'})


@api.get("/org/finished-products/template")
async def finished_products_bulk_template():
    from fastapi.responses import PlainTextResponse
    sample = [
        FINISHED_PRODUCT_TEMPLATE_HEADERS,
        ["Glossy White 600x600", "GW-6060", "600x600", "Ivory Cloud", "Glossy", "6907", "box", "1.44", "450", "18", "2", "Premium ceramic tile"],
        ["Matt Beige 800x800", "MB-8080", "800x800", "Desert Sand", "Matt", "6907", "box", "2.56", "780", "18", "2", "Anti-skid matt finish"],
    ]
    body = "\n".join([",".join(str(c) for c in row) for row in sample]) + "\n"
    return PlainTextResponse(content=body, media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="finished_products_template.csv"'})


class BulkItemsPayload(BaseModel):
    items: List[dict]


@api.post("/inventory/items/bulk")
async def bulk_upload_items(body: BulkItemsPayload, request: Request, user: dict = Depends(require_approved)):
    await _check_bulk_permission(user, "items")
    tid = user["tenant_id"]
    created, skipped, errors = 0, 0, []
    for i, raw in enumerate(body.items):
        row_no = i + 2
        try:
            sku = str(raw.get("sku", "")).strip()
            name = str(raw.get("name", "")).strip()
            if not sku or not name:
                errors.append({"row": row_no, "sku": sku, "error": "sku and name are required"}); continue
            if await db.items.find_one({"tenant_id": tid, "sku": sku}):
                skipped += 1; continue
            doc = {
                "id": str(uuid.uuid4()), "tenant_id": tid, "sku": sku, "name": name,
                "item_type": (raw.get("item_type") or "RAW").upper(),
                "unit": raw.get("unit") or "unit",
                "reorder_level": float(raw.get("reorder_level") or 0),
                "description": raw.get("description") or None,
                "standard_cost": float(raw.get("standard_cost") or 0),
                "sale_price": float(raw.get("sale_price") or 0),
                "hsn_code": raw.get("hsn_code") or None,
                "created_at": now_iso(), "created_by_email": user["email"], "source": "BULK_UPLOAD",
            }
            await db.items.insert_one(doc); created += 1
        except Exception as e:
            errors.append({"row": row_no, "sku": raw.get("sku"), "error": str(e)[:200]})
    await log_audit(user, "item.bulk_upload", "items", tid,
                    new={"created": created, "skipped": skipped, "errors": len(errors)}, request=request)
    return {"created": created, "skipped_existing": skipped, "errors": errors, "total": len(body.items)}


class BulkFinishedProductsPayload(BaseModel):
    products: List[dict]


@api.post("/org/finished-products/bulk")
async def bulk_upload_finished_products(body: BulkFinishedProductsPayload, request: Request, user: dict = Depends(require_approved)):
    await _check_bulk_permission(user, "finished_products")
    tid = user["tenant_id"]
    created, skipped, errors = 0, 0, []
    for i, raw in enumerate(body.products):
        row_no = i + 2
        try:
            code = str(raw.get("code", "")).strip()
            name = str(raw.get("name", "")).strip()
            if not code or not name:
                errors.append({"row": row_no, "code": code, "error": "code and name are required"}); continue
            if await db.finished_products.find_one({"tenant_id": tid, "code": code}):
                skipped += 1; continue
            fp_doc = {
                "id": str(uuid.uuid4()), "tenant_id": tid, "name": name, "code": code,
                "size": raw.get("size") or None, "design_name": raw.get("design_name") or None,
                "finish": raw.get("finish") or None, "hsn_code": raw.get("hsn_code") or None,
                "unit": raw.get("unit") or "box",
                "sqm_per_unit": float(raw.get("sqm_per_unit") or 0),
                "sale_price": float(raw.get("sale_price") or 0),
                "tax_percent": float(raw.get("tax_percent") or 18),
                "tds_percent": float(raw.get("tds_percent") or 0),
                "description": raw.get("description") or None,
                "active": True, "source": "BULK_UPLOAD",
                "created_by": user["email"], "created_at": now_iso(),
            }
            await db.finished_products.insert_one(fp_doc)
            if not await db.items.find_one({"tenant_id": tid, "sku": code}):
                await db.items.insert_one({
                    "id": str(uuid.uuid4()), "tenant_id": tid, "sku": code, "name": name,
                    "item_type": "FINISHED", "unit": fp_doc["unit"], "reorder_level": 0,
                    "description": (f"{fp_doc['size'] or ''} · {fp_doc['design_name'] or ''}").strip(" ·"),
                    "standard_cost": fp_doc["sale_price"], "sale_price": fp_doc["sale_price"],
                    "hsn_code": fp_doc["hsn_code"], "finished_product_id": fp_doc["id"],
                    "created_at": now_iso(),
                })
            created += 1
        except Exception as e:
            errors.append({"row": row_no, "code": raw.get("code"), "error": str(e)[:200]})
    await log_audit(user, "finished_product.bulk_upload", "finished_products", tid,
                    new={"created": created, "skipped": skipped, "errors": len(errors)}, request=request)
    return {"created": created, "skipped_existing": skipped, "errors": errors, "total": len(body.products)}



# ---------------- Finished Products master (separate from raw item master) ----------------
class FinishedProductCreate(BaseModel):
    name: str
    code: str
    size: Optional[str] = None
    design_name: Optional[str] = None
    finish: Optional[str] = None  # Glossy / Matt / Polished etc
    hsn_code: Optional[str] = None
    unit: str = "box"
    sqm_per_unit: float = 0
    sale_price: float = 0
    tax_percent: float = 18.0
    tds_percent: float = 0
    description: Optional[str] = None


@api.post("/org/finished-products")
async def create_finished_product(body: FinishedProductCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "ORG_ADMIN", "WAREHOUSE_MANAGER", "PRODUCTION_MANAGER"):
        raise HTTPException(status_code=403, detail="Inventory role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    if await db.finished_products.find_one({"tenant_id": user["tenant_id"], "code": body.code}):
        raise HTTPException(status_code=400, detail="Code already exists")
    now = now_iso()
    doc = {**body.model_dump(), "id": str(uuid.uuid4()),
           "tenant_id": user["tenant_id"], "active": True,
           "created_by": user["email"], "created_at": now}
    await db.finished_products.insert_one(doc)

    # Mirror as an item (item_type=FINISHED) so it flows through existing daily ledger,
    # stock balances, movements, GRN etc. without duplicating logic.
    existing_item = await db.items.find_one({"tenant_id": user["tenant_id"], "sku": body.code})
    if not existing_item:
        item_doc = {
            "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "sku": body.code, "name": body.name, "item_type": "FINISHED",
            "unit": body.unit or "box", "reorder_level": 0,
            "description": body.description or (f"{body.size or ''} · {body.design_name or ''}").strip(" ·"),
            "standard_cost": body.sale_price or 0, "sale_price": body.sale_price or 0,
            "hsn_code": body.hsn_code, "finished_product_id": doc["id"],
            "created_at": now,
        }
        await db.items.insert_one(item_doc)
        doc["linked_item_id"] = item_doc["id"]
        await db.finished_products.update_one({"id": doc["id"]}, {"$set": {"linked_item_id": item_doc["id"]}})
    else:
        # link back
        await db.items.update_one({"id": existing_item["id"]}, {"$set": {"finished_product_id": doc["id"]}})
        doc["linked_item_id"] = existing_item["id"]

    await log_audit(user, "finished_product.create", "finished_product", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.get("/org/finished-products")
async def list_finished_products(user: dict = Depends(require_approved)):
    if not user.get("tenant_id") and user["role"] != "SUPER_ADMIN":
        return []
    q = {} if user["role"] == "SUPER_ADMIN" else {"tenant_id": user["tenant_id"]}
    items = await db.finished_products.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


class FinishedProductPatch(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    size: Optional[str] = None
    design_name: Optional[str] = None
    finish: Optional[str] = None
    hsn_code: Optional[str] = None
    unit: Optional[str] = None
    sqm_per_unit: Optional[float] = None
    sale_price: Optional[float] = None
    tax_percent: Optional[float] = None
    tds_percent: Optional[float] = None
    description: Optional[str] = None
    active: Optional[bool] = None


@api.patch("/org/finished-products/{pid}")
async def update_finished_product(pid: str, body: FinishedProductPatch, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "ORG_ADMIN", "WAREHOUSE_MANAGER", "PRODUCTION_MANAGER"):
        raise HTTPException(status_code=403, detail="Inventory role required")
    upd = {k: v for k, v in body.model_dump().items() if v is not None}
    if not upd:
        raise HTTPException(status_code=400, detail="No fields to update")
    upd["updated_at"] = now_iso()
    res = await db.finished_products.update_one({"id": pid, "tenant_id": user["tenant_id"]}, {"$set": upd})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Not found")
    doc = await db.finished_products.find_one({"id": pid})
    await log_audit(user, "finished_product.update", "finished_product", pid, new=upd, request=request)
    return sanitize_doc(doc)


@api.delete("/org/finished-products/{pid}")
async def delete_finished_product(pid: str, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "ORG_ADMIN"):
        raise HTTPException(status_code=403, detail="Admin role required")
    res = await db.finished_products.delete_one({"id": pid, "tenant_id": user["tenant_id"]})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Not found")
    await log_audit(user, "finished_product.delete", "finished_product", pid, request=request)
    return {"ok": True}


@api.post("/inventory/warehouses")
async def create_warehouse(body: WarehouseCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "ORG_ADMIN", "WAREHOUSE_EXECUTIVE", "WAREHOUSE_MANAGER"):
        raise HTTPException(status_code=403, detail="Warehouse role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    if await db.warehouses.find_one({"tenant_id": user["tenant_id"], "code": body.code}):
        raise HTTPException(status_code=400, detail="Warehouse code exists")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "created_at": now_iso()}
    await db.warehouses.insert_one(doc)
    await log_audit(user, "warehouse.create", "warehouse", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.get("/inventory/warehouses")
async def list_warehouses(user: dict = Depends(require_approved)):
    if not user.get("tenant_id") and user["role"] != "SUPER_ADMIN":
        return []
    q = {} if user["role"] == "SUPER_ADMIN" else {"tenant_id": user["tenant_id"]}
    items = await db.warehouses.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


async def _apply_stock(tenant_id: str, item_id: str, warehouse_id: str, qty: float, unit_cost: float, batch: Optional[str]):
    """Update or insert stock balance (per tenant + item + warehouse + batch)."""
    key = {"tenant_id": tenant_id, "item_id": item_id, "warehouse_id": warehouse_id, "batch_number": batch}
    bal = await db.stock_balances.find_one(key)
    if not bal:
        await db.stock_balances.insert_one({**key, "id": str(uuid.uuid4()),
                                            "quantity": qty, "avg_cost": unit_cost, "updated_at": now_iso()})
        return
    new_qty = bal["quantity"] + qty
    new_cost = bal.get("avg_cost", 0)
    if qty > 0 and new_qty > 0:
        # weighted average
        new_cost = ((bal["quantity"] * bal.get("avg_cost", 0)) + (qty * unit_cost)) / new_qty if new_qty else unit_cost
    await db.stock_balances.update_one(key, {"$set": {"quantity": new_qty, "avg_cost": new_cost, "updated_at": now_iso()}})


@api.post("/inventory/movements")
async def create_movement(body: StockMovementCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "ORG_ADMIN", "WAREHOUSE_EXECUTIVE", "WAREHOUSE_MANAGER", "PRODUCTION_MANAGER"):
        raise HTTPException(status_code=403, detail="Inventory role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    # Validate item/warehouse exist within tenant
    item = await db.items.find_one({"id": body.item_id, "tenant_id": user["tenant_id"]})
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    wh = await db.warehouses.find_one({"id": body.warehouse_id, "tenant_id": user["tenant_id"]})
    if not wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()),
           "tenant_id": user["tenant_id"], "item_name": item["name"], "item_sku": item["sku"],
           "warehouse_name": wh["name"],
           "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso()}
    await db.stock_movements.insert_one(doc)
    if body.movement_type == "IN":
        await _apply_stock(user["tenant_id"], body.item_id, body.warehouse_id, body.quantity, body.unit_cost, body.batch_number)
    elif body.movement_type == "OUT":
        await _apply_stock(user["tenant_id"], body.item_id, body.warehouse_id, -body.quantity, body.unit_cost, body.batch_number)
    elif body.movement_type == "TRANSFER":
        if not body.to_warehouse_id:
            raise HTTPException(status_code=400, detail="to_warehouse_id required for TRANSFER")
        to_wh = await db.warehouses.find_one({"id": body.to_warehouse_id, "tenant_id": user["tenant_id"]})
        if not to_wh:
            raise HTTPException(status_code=404, detail="Destination warehouse not found")
        await _apply_stock(user["tenant_id"], body.item_id, body.warehouse_id, -body.quantity, body.unit_cost, body.batch_number)
        await _apply_stock(user["tenant_id"], body.item_id, body.to_warehouse_id, body.quantity, body.unit_cost, body.batch_number)
    await log_audit(user, f"stock.{body.movement_type.lower()}", "stock_movement", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.get("/inventory/movements")
async def list_movements(user: dict = Depends(require_approved), limit: int = 200):
    if not user.get("tenant_id"):
        return []
    items = await db.stock_movements.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(limit)
    return [sanitize_doc(i) for i in items]


@api.get("/inventory/stock")
async def stock_balances(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    bals = await db.stock_balances.find({"tenant_id": user["tenant_id"]}).to_list(2000)
    # Enrich with item/warehouse names
    items_by = {i["id"]: i async for i in db.items.find({"tenant_id": user["tenant_id"]})}
    whs_by = {w["id"]: w async for w in db.warehouses.find({"tenant_id": user["tenant_id"]})}
    out = []
    for b in bals:
        it = items_by.get(b["item_id"]) or {}
        wh = whs_by.get(b["warehouse_id"]) or {}
        out.append({
            **sanitize_doc(b),
            "item_name": it.get("name"), "item_sku": it.get("sku"), "item_type": it.get("item_type"),
            "reorder_level": it.get("reorder_level", 0), "warehouse_name": wh.get("name"),
            "below_reorder": (b["quantity"] < (it.get("reorder_level", 0) or 0)),
        })
    return out


# ---------------- Quality Control ----------------
QC_TYPES = ("INCOMING", "IN_PROCESS", "FINISHED_GOODS", "CUSTOMER_RETURN")


class QCParameter(BaseModel):
    name: str
    expected: Optional[str] = None
    actual: Optional[str] = None
    pass_fail: Optional[Literal["PASS", "FAIL"]] = None


class QCInspectionCreate(BaseModel):
    inspection_type: Literal["INCOMING", "IN_PROCESS", "FINISHED_GOODS", "CUSTOMER_RETURN"]
    reference_type: Optional[str] = None  # grn / production_order / sales_return
    reference_id: Optional[str] = None
    item_id: Optional[str] = None
    product_id: Optional[str] = None
    product_code: Optional[str] = None
    product_name: Optional[str] = None
    batch_number: Optional[str] = None
    quantity_inspected: float = 0
    parameters: List[QCParameter]
    overall_result: Literal["PASS", "FAIL", "REWORK"] = "PASS"
    rejected_quantity: float = 0
    notes: Optional[str] = None


@api.post("/qc/inspections")
async def create_inspection(body: QCInspectionCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "PRODUCTION_MANAGER", "ORG_ADMIN", "VENDOR_ADMIN"):
        raise HTTPException(status_code=403, detail="QC role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    item_name = None
    if body.item_id:
        it = await db.items.find_one({"id": body.item_id, "tenant_id": user["tenant_id"]})
        item_name = it.get("name") if it else None
    doc = {**body.model_dump(), "id": str(uuid.uuid4()),
           "tenant_id": user["tenant_id"], "item_name": item_name,
           "number": f"QC-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}",
           "inspector_id": user["id"], "inspector_email": user["email"],
           "created_at": now_iso()}
    await db.qc_inspections.insert_one(doc)
    await log_audit(user, "qc.create", "qc_inspection", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.get("/qc/inspections")
async def list_inspections(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    items = await db.qc_inspections.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


# ---------------- Production orders (extended) ----------------
class BomLine(BaseModel):
    item_id: str
    quantity: float


class ProductionOrderCreate(BaseModel):
    product_name: str
    quantity: float
    target_date: Optional[str] = None
    batch_number: Optional[str] = None
    bom: List[BomLine] = []


@api.post("/manufacturing/production-orders")
async def create_production_order(body: ProductionOrderCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("PRODUCTION_MANAGER", "ORG_ADMIN", "VENDOR_ADMIN"):
        raise HTTPException(status_code=403, detail="Production role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    bom = []
    for line in body.bom:
        it = await db.items.find_one({"id": line.item_id, "tenant_id": user["tenant_id"]})
        bom.append({"item_id": line.item_id, "item_name": it.get("name") if it else None,
                    "planned_quantity": line.quantity, "actual_quantity": 0})
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "number": f"PROD-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}",
        "product_name": body.product_name,
        "quantity": body.quantity,
        "produced_quantity": 0,
        "target_date": body.target_date,
        "batch_number": body.batch_number or f"BATCH-{uuid.uuid4().hex[:6].upper()}",
        "bom": bom,
        "status": "DRAFT",  # DRAFT, RELEASED, IN_PROGRESS, COMPLETED, CLOSED, CANCELLED
        "current_stage": "RAW_MATERIAL",
        "milestones": [
            {"stage": "RAW_MATERIAL", "status": "PENDING", "at": None},
            {"stage": "KILN_FIRING", "status": "PENDING", "at": None},
            {"stage": "QA", "status": "PENDING", "at": None},
            {"stage": "DISPATCHED", "status": "PENDING", "at": None},
        ],
        "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
    }
    await db.production_orders.insert_one(doc)
    await log_audit(user, "production.create", "production_order", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.get("/manufacturing/production-orders")
async def list_production_orders(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    items = await db.production_orders.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


class ProductionStageUpdate(BaseModel):
    stage: Literal["RAW_MATERIAL", "KILN_FIRING", "QA", "DISPATCHED"]
    note: Optional[str] = None


@api.post("/manufacturing/production-orders/{pid}/stage")
async def update_production_stage(pid: str, body: ProductionStageUpdate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("PRODUCTION_MANAGER", "ORG_ADMIN", "VENDOR_ADMIN", "VENDOR_STAFF"):
        raise HTTPException(status_code=403, detail="Production role required")
    doc = await db.production_orders.find_one({"id": pid, "tenant_id": user["tenant_id"]})
    if not doc:
        raise HTTPException(status_code=404, detail="Production order not found")
    stages = ["RAW_MATERIAL", "KILN_FIRING", "QA", "DISPATCHED"]
    idx = stages.index(body.stage)
    for i, m in enumerate(doc["milestones"]):
        if i < idx:
            m["status"] = "DONE"
            if not m.get("at"):
                m["at"] = now_iso()
        elif i == idx:
            m["status"] = "ACTIVE"
            m["at"] = now_iso()
            m["note"] = body.note
        else:
            m["status"] = "PENDING"
    new_status = "IN_PROGRESS" if idx < 3 else "COMPLETED"
    await db.production_orders.update_one({"id": pid}, {"$set": {
        "milestones": doc["milestones"], "current_stage": body.stage,
        "status": new_status, "updated_at": now_iso(),
    }})
    await log_audit(user, "production.stage", "production_order", pid,
                    new={"stage": body.stage}, request=request)
    return {"ok": True, "stage": body.stage, "status": new_status}


# ===========================================================================
# TileERP Phase 4 — Finance: Ledgers · Aging · Credit/Debit Notes · Payments
# ===========================================================================
class SalesInvoiceCreate(BaseModel):
    customer_email: EmailStr
    customer_name: str
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    due_date: Optional[str] = None
    amount: float
    tax_amount: float = 0
    description: Optional[str] = None


async def _post_customer_ledger(tenant_id: str, customer_email: str, customer_name: str,
                                 entry_type: str, reference_id: str, reference_number: str,
                                 amount: float, date_iso: str, description: str = ""):
    """Post a single customer ledger entry. amount>0 = debit (customer owes), <0 = credit (received)."""
    entry = {
        "id": str(uuid.uuid4()),
        "tenant_id": tenant_id,
        "customer_email": customer_email.lower(),
        "customer_name": customer_name,
        "entry_type": entry_type,  # INVOICE, PAYMENT, CREDIT_NOTE, DEBIT_NOTE, ADJUSTMENT
        "reference_id": reference_id,
        "reference_number": reference_number,
        "debit": amount if amount > 0 else 0,
        "credit": -amount if amount < 0 else 0,
        "amount": amount,  # signed
        "date": date_iso,
        "description": description,
        "created_at": now_iso(),
    }
    await db.customer_ledger.insert_one(entry)
    return entry


@api.post("/finance/sales-invoices")
async def create_sales_invoice(body: SalesInvoiceCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("FINANCE_MANAGER", "ORG_ADMIN", "SALES_MANAGER", "VENDOR_ADMIN"):
        raise HTTPException(status_code=403, detail="Finance/Sales role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    inv_no = body.invoice_number or f"INV-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}"
    inv_date = body.invoice_date or now_iso()
    due = body.due_date or (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    total = body.amount + body.tax_amount
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "customer_email": body.customer_email.lower(),
        "customer_name": body.customer_name,
        "number": inv_no,
        "invoice_date": inv_date,
        "due_date": due,
        "amount": body.amount,
        "tax_amount": body.tax_amount,
        "total": total,
        "paid_amount": 0,
        "outstanding": total,
        "status": "OPEN",  # OPEN, PARTIALLY_PAID, PAID, OVERDUE
        "description": body.description,
        "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
    }
    await db.sales_invoices.insert_one(doc)
    await _post_customer_ledger(
        user["tenant_id"], body.customer_email, body.customer_name,
        "INVOICE", doc["id"], inv_no, total, inv_date,
        body.description or f"Invoice {inv_no}",
    )
    await log_audit(user, "sales_invoice.create", "sales_invoice", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.get("/finance/sales-invoices")
async def list_sales_invoices(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    items = await db.sales_invoices.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.get("/finance/customer-ledger")
async def customer_ledger(user: dict = Depends(require_approved), customer_email: Optional[str] = None):
    if not user.get("tenant_id"):
        return []
    q = {"tenant_id": user["tenant_id"]}
    if customer_email:
        q["customer_email"] = customer_email.lower()
    entries = await db.customer_ledger.find(q).sort("date", 1).to_list(2000)
    running = 0
    out = []
    for e in entries:
        running += e.get("amount", 0)
        out.append({**sanitize_doc(e), "running_balance": round(running, 2)})
    return out


@api.get("/qc/incoming-search")
async def qc_incoming_search(q: str = "", user: dict = Depends(require_approved)):
    """Unified search across items, POs and GRNs for QC Incoming inspection picker."""
    if not user.get("tenant_id"):
        return []
    tid = user["tenant_id"]
    ql = (q or "").strip().lower()
    out = []
    # Items (raw + finished)
    item_q = {"tenant_id": tid}
    if ql:
        item_q["$or"] = [
            {"name": {"$regex": ql, "$options": "i"}},
            {"sku": {"$regex": ql, "$options": "i"}},
        ]
    async for it in db.items.find(item_q).limit(30):
        out.append({
            "type": "ITEM", "id": it["id"], "code": it.get("sku"), "name": it.get("name"),
            "sub": it.get("item_type") or "", "unit": it.get("unit"),
        })
    # POs
    po_q = {"tenant_id": tid}
    if ql:
        po_q["number"] = {"$regex": ql, "$options": "i"}
    async for po in db.purchase_orders.find(po_q).sort("created_at", -1).limit(20):
        out.append({
            "type": "PO", "id": po["id"], "code": po.get("number"),
            "name": po.get("title") or f"PO {po.get('number')}", "sub": po.get("vendor_name"),
        })
    # GRNs
    grn_q = {"tenant_id": tid}
    if ql:
        grn_q["number"] = {"$regex": ql, "$options": "i"}
    async for g in db.grns.find(grn_q).sort("created_at", -1).limit(20):
        out.append({
            "type": "GRN", "id": g["id"], "code": g.get("number"),
            "name": f"GRN {g.get('number')}", "sub": f"vs {g.get('po_number')} · {g.get('vendor_name')}",
        })
    return out



@api.get("/finance/vendor-ledger")
async def vendor_ledger(user: dict = Depends(require_approved), vendor_email: Optional[str] = None):
    """Vendor ledger derived from vendor_invoices + vendor payments."""
    if not user.get("tenant_id"):
        return []
    q = {"tenant_id": user["tenant_id"]}
    if vendor_email:
        q["vendor_email"] = vendor_email.lower()
    entries = await db.vendor_ledger.find(q).sort("date", 1).to_list(2000)
    running = 0
    out = []
    for e in entries:
        running += e.get("amount", 0)
        out.append({**sanitize_doc(e), "running_balance": round(running, 2)})
    return out


@api.get("/finance/aging")
async def aging_report(kind: str = "RECEIVABLES", user: dict = Depends(require_approved)):
    """0-30 / 31-60 / 61-90 / 91-180 / 180+ buckets per party.
    kind=RECEIVABLES → aggregate from sales_invoices grouped by customer.
    kind=PAYABLES → aggregate from vendor_invoices grouped by vendor.
    """
    if not user.get("tenant_id"):
        return []
    is_payables = (kind or "").upper() == "PAYABLES"
    source_col = db.vendor_invoices if is_payables else db.sales_invoices
    invoices = await source_col.find({"tenant_id": user["tenant_id"], "outstanding": {"$gt": 0}}).to_list(2000)
    now = datetime.now(timezone.utc)
    buckets = {}
    for inv in invoices:
        try:
            due_dt = datetime.fromisoformat((inv.get("due_date") or "").replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=timezone.utc)
        except Exception:
            due_dt = now
        days = max(0, (now - due_dt).days)
        if days <= 30:
            bucket = "b0_30"
        elif days <= 60:
            bucket = "b31_60"
        elif days <= 90:
            bucket = "b61_90"
        elif days <= 180:
            bucket = "b91_180"
        else:
            bucket = "b180_plus"
        if is_payables:
            key = inv.get("vendor_tenant_id") or inv.get("vendor_email") or inv.get("vendor_name") or "unknown"
            entry = buckets.setdefault(key, {
                "vendor_email": inv.get("vendor_email"), "vendor_name": inv.get("vendor_name"),
                "b0_30": 0, "b31_60": 0, "b61_90": 0, "b91_180": 0, "b180_plus": 0, "total": 0,
            })
        else:
            key = inv.get("customer_email") or inv.get("customer_name") or "unknown"
            entry = buckets.setdefault(key, {
                "customer_email": key, "customer_name": inv.get("customer_name"),
                "b0_30": 0, "b31_60": 0, "b61_90": 0, "b91_180": 0, "b180_plus": 0, "total": 0,
            })
        entry[bucket] += inv.get("outstanding") or 0
        entry["total"] += inv.get("outstanding") or 0
    return list(buckets.values())


# ---------------- Credit / Debit Notes ----------------
class NoteCreate(BaseModel):
    customer_email: Optional[EmailStr] = None  # for credit note
    vendor_tenant_id: Optional[str] = None     # for debit note
    customer_name: Optional[str] = None
    reference_invoice: Optional[str] = None
    amount: float
    reason: str
    description: Optional[str] = None


@api.post("/finance/credit-notes")
async def create_credit_note(body: NoteCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("FINANCE_MANAGER", "ORG_ADMIN", "SALES_MANAGER", "VENDOR_ADMIN"):
        raise HTTPException(status_code=403, detail="Finance role required")
    if not body.customer_email or not body.customer_name:
        raise HTTPException(status_code=400, detail="customer_email and customer_name required")
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "number": f"CN-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}",
        "customer_email": body.customer_email.lower(),
        "customer_name": body.customer_name,
        "reference_invoice": body.reference_invoice,
        "amount": body.amount,
        "reason": body.reason,
        "description": body.description,
        "status": "DRAFT",  # DRAFT, SUBMITTED, ACCEPTED, REJECTED, HOLD, CANCELLED
        "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
    }
    await db.credit_notes.insert_one(doc)
    await log_audit(user, "credit_note.create", "credit_note", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


class NoteAction(BaseModel):
    action: Literal["SUBMIT", "ACCEPT", "REJECT", "HOLD", "CANCEL"]


@api.post("/finance/credit-notes/{nid}/action")
async def credit_note_action(nid: str, body: NoteAction, request: Request, user: dict = Depends(require_approved)):
    note = await db.credit_notes.find_one({"id": nid, "tenant_id": user["tenant_id"]})
    if not note:
        raise HTTPException(status_code=404, detail="Credit note not found")
    mapping = {"SUBMIT": "SUBMITTED", "ACCEPT": "ACCEPTED", "REJECT": "REJECTED", "HOLD": "HOLD", "CANCEL": "CANCELLED"}
    new_status = mapping[body.action]
    await db.credit_notes.update_one({"id": nid}, {"$set": {"status": new_status, "updated_at": now_iso()}})
    if body.action == "ACCEPT":
        # Post to customer ledger as credit (reduces outstanding)
        await _post_customer_ledger(
            user["tenant_id"], note["customer_email"], note["customer_name"],
            "CREDIT_NOTE", note["id"], note["number"],
            -note["amount"], now_iso(),
            f"Credit note {note['number']} accepted",
        )
    await log_audit(user, f"credit_note.{body.action.lower()}", "credit_note", nid, new={"status": new_status}, request=request)
    return {"ok": True, "status": new_status}


@api.get("/finance/credit-notes")
async def list_credit_notes(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    items = await db.credit_notes.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/finance/debit-notes")
async def create_debit_note(body: NoteCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("FINANCE_MANAGER", "ORG_ADMIN", "PROCUREMENT_MANAGER"):
        raise HTTPException(status_code=403, detail="Finance/Procurement role required")
    if not body.vendor_tenant_id:
        raise HTTPException(status_code=400, detail="vendor_tenant_id required")
    vt = await db.tenants.find_one({"id": body.vendor_tenant_id})
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "number": f"DN-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}",
        "vendor_tenant_id": body.vendor_tenant_id,
        "vendor_name": vt.get("name") if vt else None,
        "reference_invoice": body.reference_invoice,
        "amount": body.amount,
        "reason": body.reason,
        "description": body.description,
        "status": "DRAFT",
        "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
    }
    await db.debit_notes.insert_one(doc)
    await log_audit(user, "debit_note.create", "debit_note", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/finance/debit-notes/{nid}/action")
async def debit_note_action(nid: str, body: NoteAction, request: Request, user: dict = Depends(require_approved)):
    note = await db.debit_notes.find_one({"id": nid, "tenant_id": user["tenant_id"]})
    if not note:
        raise HTTPException(status_code=404, detail="Debit note not found")
    mapping = {"SUBMIT": "SUBMITTED", "ACCEPT": "ACCEPTED", "REJECT": "REJECTED", "HOLD": "HOLD", "CANCEL": "CANCELLED"}
    new_status = mapping[body.action]
    await db.debit_notes.update_one({"id": nid}, {"$set": {"status": new_status, "updated_at": now_iso()}})
    await log_audit(user, f"debit_note.{body.action.lower()}", "debit_note", nid, new={"status": new_status}, request=request)
    return {"ok": True, "status": new_status}


@api.get("/finance/debit-notes")
async def list_debit_notes(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    items = await db.debit_notes.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


# ---------------- Payments ----------------
class PaymentAllocation(BaseModel):
    invoice_id: str
    amount: float


class PaymentCreate(BaseModel):
    customer_email: EmailStr
    customer_name: str
    method: Literal["NEFT", "RTGS", "IMPS", "BANK_TRANSFER", "CHEQUE", "CASH"]
    amount: float
    reference: Optional[str] = None  # cheque no / utr
    date: Optional[str] = None
    allocations: List[PaymentAllocation] = []  # optional: distribute across invoices
    notes: Optional[str] = None


@api.post("/finance/payments")
async def record_payment(body: PaymentCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("FINANCE_MANAGER", "ORG_ADMIN", "VENDOR_ADMIN", "VENDOR_STAFF", "DISTRIBUTOR"):
        raise HTTPException(status_code=403, detail="Finance role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    pay_date = body.date or now_iso()
    pay_doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "number": f"PMT-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}",
        "customer_email": body.customer_email.lower(),
        "customer_name": body.customer_name,
        "method": body.method,
        "amount": body.amount,
        "reference": body.reference,
        "date": pay_date,
        "allocations": [a.model_dump() for a in body.allocations],
        "unallocated": body.amount - sum(a.amount for a in body.allocations),
        "notes": body.notes,
        "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
    }
    await db.payments.insert_one(pay_doc)
    # Apply allocations against invoices
    for alloc in body.allocations:
        inv = await db.sales_invoices.find_one({"id": alloc.invoice_id, "tenant_id": user["tenant_id"]})
        if not inv:
            continue
        new_paid = inv.get("paid_amount", 0) + alloc.amount
        new_outstanding = max(0, inv["total"] - new_paid)
        new_status = "PAID" if new_outstanding == 0 else ("PARTIALLY_PAID" if new_paid > 0 else inv["status"])
        await db.sales_invoices.update_one({"id": inv["id"]}, {"$set": {
            "paid_amount": new_paid, "outstanding": new_outstanding,
            "status": new_status, "updated_at": now_iso(),
        }})
    # Post ledger entry (credit = inflow)
    await _post_customer_ledger(
        user["tenant_id"], body.customer_email, body.customer_name,
        "PAYMENT", pay_doc["id"], pay_doc["number"],
        -body.amount, pay_date,
        f"Payment via {body.method}" + (f" ref {body.reference}" if body.reference else ""),
    )
    await log_audit(user, "payment.create", "payment", pay_doc["id"], new=pay_doc, request=request)
    return sanitize_doc(pay_doc)


@api.get("/finance/payments")
async def list_payments(kind: str = "RECEIVABLES", user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    q = {"tenant_id": user["tenant_id"]}
    # Split by direction: PAYABLES → payments made to vendors; RECEIVABLES → payments received from customers
    if (kind or "").upper() == "PAYABLES":
        q["direction"] = "OUT"
    else:
        # Legacy payments have no direction field — treat as customer payments (IN)
        q["$or"] = [{"direction": "IN"}, {"direction": {"$exists": False}}]
    items = await db.payments.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


# ---------------- Payment reminders ----------------
class ReminderCreate(BaseModel):
    invoice_id: str
    level: int = 1  # 1=Executive, 2=Manager, 3=Finance Mgr, 4=Org Admin
    note: Optional[str] = None


@api.post("/finance/reminders")
async def create_reminder(body: ReminderCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("FINANCE_MANAGER", "ORG_ADMIN", "SALES_MANAGER", "CRM_EXECUTIVE", "VENDOR_ADMIN"):
        raise HTTPException(status_code=403, detail="Finance/Sales role required")
    inv = await db.sales_invoices.find_one({"id": body.invoice_id, "tenant_id": user["tenant_id"]})
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    reminder = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "invoice_id": inv["id"], "invoice_number": inv["number"],
        "customer_email": inv["customer_email"], "customer_name": inv["customer_name"],
        "level": body.level,
        "note": body.note,
        "sent_by": user["email"],
        "sent_at": now_iso(),
        "channel": "IN_APP",
    }
    await db.payment_reminders.insert_one(reminder)
    # Notify customer's user account if exists in our system
    cust_user = await db.users.find_one({"email": inv["customer_email"]})
    if cust_user:
        await notify(cust_user["id"], title=f"Payment reminder for {inv['number']}",
                     body=f"Outstanding ₹{inv['outstanding']:,.2f}. {body.note or ''}",
                     link="/buyer", kind="warning")
    await log_audit(user, "reminder.send", "payment_reminder", reminder["id"], new=reminder, request=request)
    return sanitize_doc(reminder)


@api.get("/finance/reminders")
async def list_reminders(user: dict = Depends(require_approved), invoice_id: Optional[str] = None):
    if not user.get("tenant_id"):
        return []
    q = {"tenant_id": user["tenant_id"]}
    if invoice_id:
        q["invoice_id"] = invoice_id
    items = await db.payment_reminders.find(q).sort("sent_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


# ===========================================================================
# TileERP Phase 7 — Tally / SAP integration shells
# ===========================================================================
class IntegrationConfig(BaseModel):
    kind: Literal["TALLY", "SAP"]
    enabled: bool = False
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    company_name: Optional[str] = None  # Tally company name
    mode: Literal["MANUAL", "SCHEDULED", "REALTIME"] = "MANUAL"


@api.get("/integrations/config")
async def get_integration_config(user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "FINANCE_MANAGER"):
        raise HTTPException(status_code=403, detail="Org Admin / Finance Manager only")
    if not user.get("tenant_id"):
        return []
    items = await db.integrations.find({"tenant_id": user["tenant_id"]}).to_list(20)
    # Hide api_key in list view
    safe = []
    for i in items:
        d = sanitize_doc(i)
        if d.get("api_key"):
            d["api_key"] = "•••" + d["api_key"][-4:]
        safe.append(d)
    return safe


@api.post("/integrations/config")
async def upsert_integration_config(body: IntegrationConfig, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "FINANCE_MANAGER"):
        raise HTTPException(status_code=403, detail="Org Admin / Finance Manager only")
    existing = await db.integrations.find_one({"tenant_id": user["tenant_id"], "kind": body.kind})
    payload = {**body.model_dump(), "tenant_id": user["tenant_id"], "updated_at": now_iso()}
    if existing:
        await db.integrations.update_one({"id": existing["id"]}, {"$set": payload})
        new = await db.integrations.find_one({"id": existing["id"]})
    else:
        payload["id"] = str(uuid.uuid4())
        payload["created_at"] = now_iso()
        await db.integrations.insert_one(payload)
        new = payload
    await log_audit(user, "integration.upsert", "integration", new["id"],
                    new={"kind": body.kind, "enabled": body.enabled, "mode": body.mode}, request=request)
    d = sanitize_doc(new)
    if d.get("api_key"):
        d["api_key"] = "•••" + d["api_key"][-4:]
    return d


def _tally_sync(cfg: dict, payload: dict) -> dict:
    """Real call to Tally HTTP/XML API. Returns {ok, response or error}."""
    if not cfg.get("base_url"):
        return {"ok": False, "error": "Tally base_url not configured"}
    try:
        # Tally accepts XML body via POST
        body_xml = payload.get("xml") or "<ENVELOPE><HEADER><TALLYREQUEST>Export Data</TALLYREQUEST></HEADER></ENVELOPE>"
        r = requests.post(cfg["base_url"], data=body_xml, headers={"Content-Type": "text/xml"}, timeout=30)
        return {"ok": r.ok, "status_code": r.status_code, "body": r.text[:500]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _sap_sync(cfg: dict, path: str = "/sap/opu/odata/sap/API_BUSINESS_PARTNER/A_BusinessPartner") -> dict:
    """Sample call to SAP api.sap.com OData. Provide your sandbox API key in api_key."""
    if not cfg.get("base_url"):
        return {"ok": False, "error": "SAP base_url not configured"}
    headers = {"Accept": "application/json"}
    if cfg.get("api_key"):
        headers["APIKey"] = cfg["api_key"]
    try:
        r = requests.get(cfg["base_url"].rstrip("/") + path, headers=headers, timeout=30, params={"$top": 5, "$format": "json"})
        return {"ok": r.ok, "status_code": r.status_code, "body": r.text[:500]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class SyncRequest(BaseModel):
    kind: Literal["TALLY", "SAP"]
    entity: Optional[str] = "ping"  # ping / customers / vendors / invoices / payments
    payload: Optional[dict] = None


@api.post("/integrations/sync")
async def integration_sync(body: SyncRequest, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "FINANCE_MANAGER"):
        raise HTTPException(status_code=403, detail="Org Admin / Finance Manager only")
    cfg = await db.integrations.find_one({"tenant_id": user["tenant_id"], "kind": body.kind})
    if not cfg:
        raise HTTPException(status_code=400, detail=f"{body.kind} not configured")
    if not cfg.get("enabled"):
        raise HTTPException(status_code=400, detail=f"{body.kind} integration is disabled")
    if body.kind == "TALLY":
        result = _tally_sync(cfg, body.payload or {})
    else:
        result = _sap_sync(cfg)
    log = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "kind": body.kind,
        "entity": body.entity,
        "request_payload": body.payload,
        "response": result,
        "success": result.get("ok", False),
        "triggered_by": user["email"],
        "created_at": now_iso(),
    }
    await db.integration_logs.insert_one(log)
    await log_audit(user, f"integration.sync.{body.kind.lower()}", "integration", cfg["id"],
                    new={"entity": body.entity, "success": log["success"]}, request=request)
    return {**sanitize_doc(log)}


@api.get("/integrations/logs")
async def integration_logs(user: dict = Depends(require_approved), kind: Optional[str] = None, limit: int = 100):
    if user["role"] not in ("ORG_ADMIN", "FINANCE_MANAGER", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Org Admin / Finance Manager only")
    q = {} if user["role"] == "SUPER_ADMIN" else {"tenant_id": user.get("tenant_id")}
    if kind:
        q["kind"] = kind
    items = await db.integration_logs.find(q).sort("created_at", -1).to_list(limit)
    return [sanitize_doc(i) for i in items]


# ===========================================================================
# End TileERP Phase 2/4/7
# ===========================================================================


# ===========================================================================
# Phase 1.5 — Org Admin: Roles, Permissions, Delegation & Security Controls
# ===========================================================================
import hashlib  # noqa: E402

PERMISSION_CATALOG = {
    "procurement": ["view", "create", "submit", "approve"],
    "inventory":   ["view", "create", "edit", "move"],
    "warehouse":   ["view", "create", "edit"],
    "qc":          ["view", "create", "decide"],
    "manufacturing": ["view", "create", "edit"],
    "finance":     ["view", "create", "post", "record_payment"],
    "sales":       ["view", "create", "approve"],
    "crm":         ["view", "create", "edit"],
    "vendors":     ["view", "manage"],
    "users":       ["view", "invite", "manage"],
    "roles":       ["view", "manage"],
    "approvals":   ["view", "act", "configure", "delegate"],
    "security":    ["view", "manage"],
    "audit":       ["view"],
    "settings":    ["view", "manage"],
    "integrations": ["view", "manage"],
}

# Built-in (system) roles — non-deletable, with default permission bundles
BUILTIN_ROLES = {
    "SUPER_ADMIN":        {"description": "Projexino HQ — global controls", "permissions": ["*"]},
    "ORG_ADMIN":          {"description": "Tenant administrator — full org access",
                            "permissions": [f"{m}.{a}" for m, acts in PERMISSION_CATALOG.items() for a in acts]},
    "PROCUREMENT_MANAGER":{"description": "Procurement leader",
                            "permissions": ["procurement.view","procurement.create","procurement.submit","procurement.approve",
                                            "vendors.view","approvals.view","approvals.act","audit.view"]},
    "FINANCE_MANAGER":    {"description": "Finance lead",
                            "permissions": ["finance.view","finance.create","finance.post","finance.record_payment","audit.view","approvals.view","approvals.act"]},
    "INVENTORY_MANAGER":  {"description": "Inventory & warehouse lead",
                            "permissions": ["inventory.view","inventory.create","inventory.edit","inventory.move","warehouse.view","warehouse.create","warehouse.edit"]},
    "PRODUCTION_MANAGER": {"description": "Manufacturing lead",
                            "permissions": ["manufacturing.view","manufacturing.create","manufacturing.edit","qc.view","qc.decide"]},
    "SALES_MANAGER":      {"description": "Sales operations lead",
                            "permissions": ["sales.view","sales.create","sales.approve","crm.view","crm.create","crm.edit",
                                            "inventory.view","warehouse.view","finance.view","approvals.view","approvals.act"]},
    "SALES_EXECUTIVE":    {"description": "Field sales executive",
                            "permissions": ["sales.view","sales.create","crm.view","crm.create","crm.edit","inventory.view"]},
    "SALES_COORDINATOR":  {"description": "Sales coordinator (back-office)",
                            "permissions": ["sales.view","sales.create","crm.view","crm.edit"]},
    "CRM_EXECUTIVE":      {"description": "CRM operator",
                            "permissions": ["crm.view","crm.create","crm.edit"]},
    "DEALER":             {"description": "Dealer portal user — browse catalogue, place orders, manage payments",
                            "permissions": []},
    "DISTRIBUTOR":        {"description": "Regional distributor — buy from manufacturer, sell to dealers, manage warehouses & logistics",
                            "permissions": ["sales.view","sales.create","sales.approve","crm.view","crm.create","crm.edit",
                                            "inventory.view","inventory.create","inventory.edit","inventory.move",
                                            "warehouse.view","warehouse.create","warehouse.edit",
                                            "procurement.view","procurement.create","procurement.submit","procurement.approve",
                                            "finance.view","finance.record_payment",
                                            "approvals.view","approvals.act"]},
    "WAREHOUSE_EXECUTIVE":{"description": "Warehouse operator",
                            "permissions": ["inventory.view","inventory.move","warehouse.view"]},
    "WAREHOUSE_MANAGER":  {"description": "Warehouse manager — full warehouse ops: GRN, picking, packing, dispatch, transfers, audits, equipment & barcode",
                            "permissions": ["inventory.view","inventory.create","inventory.edit","inventory.move",
                                            "warehouse.view","warehouse.create","warehouse.edit",
                                            "qc.view","qc.create","qc.decide",
                                            "approvals.view","audit.view"]},
    "VENDOR_ADMIN":       {"description": "Vendor tenant admin", "permissions": []},
    "VENDOR_STAFF":       {"description": "Vendor team member", "permissions": []},
    "BUYER":              {"description": "B2B marketplace buyer", "permissions": []},
}


# ---------- Models ----------
class RoleCreate(BaseModel):
    name: str
    description: Optional[str] = None
    permissions: List[str] = []
    parent_role: Optional[str] = None   # role name of parent (for inheritance)


class RoleUpdate(BaseModel):
    description: Optional[str] = None
    permissions: Optional[List[str]] = None
    parent_role: Optional[str] = None


class DelegationCreate(BaseModel):
    delegate_user_id: str
    entity_types: List[str] = []  # empty = all entity types
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    permanent: bool = False
    reason: Optional[str] = None


class SecurityPolicyUpdate(BaseModel):
    password_min_length: Optional[int] = None
    require_uppercase: Optional[bool] = None
    require_lowercase: Optional[bool] = None
    require_digit: Optional[bool] = None
    require_symbol: Optional[bool] = None
    password_expiry_days: Optional[int] = None       # 0 = never
    password_history_count: Optional[int] = None      # 0 = no history
    max_failed_attempts: Optional[int] = None
    lockout_minutes: Optional[int] = None
    idle_timeout_minutes: Optional[int] = None        # 0 = disabled
    session_lifetime_hours: Optional[int] = None      # absolute session cap
    require_mfa_for_roles: Optional[List[str]] = None


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


DEFAULT_SECURITY_POLICY = {
    "password_min_length": 8,
    "require_uppercase": True,
    "require_lowercase": True,
    "require_digit": True,
    "require_symbol": False,
    "password_expiry_days": 0,
    "password_history_count": 3,
    "max_failed_attempts": 5,
    "lockout_minutes": 15,
    "idle_timeout_minutes": 30,
    "session_lifetime_hours": 12,
    "require_mfa_for_roles": [],
}


# ---------- Helpers ----------
async def _get_policy(tenant_id: Optional[str]) -> dict:
    if not tenant_id:
        return {**DEFAULT_SECURITY_POLICY}
    doc = await db.security_policies.find_one({"tenant_id": tenant_id})
    if not doc:
        return {**DEFAULT_SECURITY_POLICY}
    pol = {**DEFAULT_SECURITY_POLICY, **{k: v for k, v in doc.items() if k not in ("_id", "id", "tenant_id", "created_at", "updated_at")}}
    return pol


def _validate_password(pwd: str, pol: dict) -> Optional[str]:
    if len(pwd) < pol.get("password_min_length", 8):
        return f"Password must be at least {pol['password_min_length']} characters"
    if pol.get("require_uppercase") and not any(c.isupper() for c in pwd):
        return "Password must contain an uppercase letter"
    if pol.get("require_lowercase") and not any(c.islower() for c in pwd):
        return "Password must contain a lowercase letter"
    if pol.get("require_digit") and not any(c.isdigit() for c in pwd):
        return "Password must contain a digit"
    if pol.get("require_symbol") and pwd.isalnum():
        return "Password must contain a symbol"
    return None


def _device_fp(request: Optional[Request]) -> str:
    if not request:
        return ""
    ua = request.headers.get("user-agent", "")
    ip = request.client.host if request.client else ""
    return hashlib.sha256(f"{ua}|{ip}".encode()).hexdigest()[:32]


async def _create_session(user: dict, request: Optional[Request], jti: str, mfa_used: bool = False) -> dict:
    pol = await _get_policy(user.get("tenant_id"))
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=pol.get("session_lifetime_hours", 12))
    sess = {
        "id": str(uuid.uuid4()),
        "tenant_id": user.get("tenant_id"),
        "user_id": user["id"],
        "user_email": user.get("email"),
        "jti": jti,
        "device_fingerprint": _device_fp(request),
        "ip": request.client.host if request and request.client else None,
        "user_agent": request.headers.get("user-agent") if request else None,
        "mfa_used": mfa_used,
        "created_at": now.isoformat(),
        "last_active_at": now.isoformat(),
        "expires_at": expires.isoformat(),
        "revoked": False,
        "revoked_at": None,
        "revoked_by": None,
    }
    await db.user_sessions.insert_one(sess)
    return sess


async def _log_login_event(email: str, user: Optional[dict], success: bool, request: Optional[Request],
                            failure_reason: Optional[str] = None, mfa_used: bool = False):
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": (user or {}).get("tenant_id"),
        "user_id": (user or {}).get("id"),
        "email": email,
        "success": success,
        "failure_reason": failure_reason,
        "mfa_used": mfa_used,
        "ip": request.client.host if request and request.client else None,
        "user_agent": request.headers.get("user-agent") if request else None,
        "device_fingerprint": _device_fp(request),
        "created_at": now_iso(),
    }
    await db.login_events.insert_one(doc)


async def _get_active_delegation(user: dict, entity_type: str) -> Optional[dict]:
    """If `user` has been delegated approvals (acts on behalf of an original approver),
    return the delegation doc with the original delegator's role. Used so that a
    delegate can act on a step whose `approver_role` differs from theirs."""
    today = now_iso()[:10]
    cursor = db.delegations.find({
        "tenant_id": user.get("tenant_id"),
        "delegate_user_id": user["id"],
        "active": True,
    })
    async for d in cursor:
        if d.get("entity_types") and entity_type not in d["entity_types"]:
            continue
        if not d.get("permanent"):
            if d.get("start_date") and today < d["start_date"]:
                continue
            if d.get("end_date") and today > d["end_date"]:
                continue
        return d
    return None


# ---------- Role endpoints ----------
@api.get("/permissions/catalog")
async def permissions_catalog(user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Forbidden")
    return {"catalog": PERMISSION_CATALOG, "builtin_roles": BUILTIN_ROLES}


@api.get("/roles")
async def list_roles(user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Forbidden")
    out = []
    # For ORG_ADMIN: only show roles included in the tenant's active plan.
    # Hide platform-level roles (SUPER_ADMIN, BUYER, VENDOR_*, DEALER_*, DISTRIBUTOR_*, etc.).
    allowed_system_roles: Optional[set] = None
    plan_role_descriptions: dict = {}
    if user["role"] == "ORG_ADMIN" and user.get("tenant_id"):
        try:
            plan = await _build_effective_plan(user["tenant_id"])
            allowed_system_roles = {r["code"] for r in plan.get("enabled_roles", [])}
            allowed_system_roles.add("ORG_ADMIN")
            plan_role_descriptions = {r["code"]: r.get("name") for r in plan.get("enabled_roles", [])}
        except Exception:
            allowed_system_roles = set(ORG_PORTAL_ROLES)
    seen = set()
    for name, meta in BUILTIN_ROLES.items():
        if allowed_system_roles is not None and name not in allowed_system_roles:
            continue
        out.append({"name": name, "description": meta["description"],
                    "permissions": meta["permissions"], "parent_role": None,
                    "is_system": True, "id": f"system:{name}"})
        seen.add(name)
    # Surface any plan roles that aren't in BUILTIN_ROLES (e.g. STORE_MANAGER, DISPATCH_MANAGER)
    if allowed_system_roles is not None:
        for code in allowed_system_roles:
            if code in seen:
                continue
            out.append({
                "name": code,
                "description": plan_role_descriptions.get(code, code.replace("_", " ").title()),
                "permissions": [],
                "parent_role": None,
                "is_system": True,
                "id": f"system:{code}",
            })
    if user.get("tenant_id"):
        custom = await db.roles.find({"tenant_id": user["tenant_id"]}).to_list(200)
        for r in custom:
            out.append({**sanitize_doc(r), "is_system": False})
    return out


@api.post("/roles")
async def create_role(body: RoleCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Only Org Admin can manage roles")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    name = body.name.strip().upper().replace(" ", "_")
    if name in BUILTIN_ROLES:
        raise HTTPException(status_code=400, detail="Name conflicts with a built-in role")
    if await db.roles.find_one({"tenant_id": user["tenant_id"], "name": name}):
        raise HTTPException(status_code=400, detail="Role name already exists")
    # validate permission keys
    valid_keys = {f"{m}.{a}" for m, acts in PERMISSION_CATALOG.items() for a in acts}
    invalid = [p for p in body.permissions if p != "*" and p not in valid_keys]
    if invalid:
        raise HTTPException(status_code=400, detail=f"Invalid permission keys: {invalid}")
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "name": name,
        "description": body.description or "",
        "permissions": body.permissions,
        "parent_role": body.parent_role,
        "created_at": now_iso(),
        "created_by": user["id"],
    }
    await db.roles.insert_one(doc)
    await log_audit(user, "role.create", "role", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.put("/roles/{role_id}")
async def update_role(role_id: str, body: RoleUpdate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Only Org Admin can manage roles")
    prev = await db.roles.find_one({"id": role_id, "tenant_id": user["tenant_id"]})
    if not prev:
        raise HTTPException(status_code=404, detail="Role not found")
    update = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    update["updated_at"] = now_iso()
    if "permissions" in update:
        valid_keys = {f"{m}.{a}" for m, acts in PERMISSION_CATALOG.items() for a in acts}
        invalid = [p for p in update["permissions"] if p != "*" and p not in valid_keys]
        if invalid:
            raise HTTPException(status_code=400, detail=f"Invalid permission keys: {invalid}")
    await db.roles.update_one({"id": role_id}, {"$set": update})
    new = await db.roles.find_one({"id": role_id})
    await log_audit(user, "role.update", "role", role_id, prev=sanitize_doc(prev), new=sanitize_doc(new), request=request)
    return sanitize_doc(new)


@api.post("/roles/{role_id}/clone")
async def clone_role(role_id: str, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Forbidden")
    # support cloning a built-in OR custom role
    if role_id.startswith("system:"):
        src_name = role_id.split(":", 1)[1]
        meta = BUILTIN_ROLES.get(src_name)
        if not meta:
            raise HTTPException(status_code=404, detail="System role not found")
        base = {"name": src_name, "description": meta["description"], "permissions": list(meta["permissions"])}
    else:
        src = await db.roles.find_one({"id": role_id, "tenant_id": user["tenant_id"]})
        if not src:
            raise HTTPException(status_code=404, detail="Role not found")
        base = {"name": src["name"], "description": src.get("description", ""),
                "permissions": list(src.get("permissions", [])), "parent_role": src.get("parent_role")}
    suffix = uuid.uuid4().hex[:4].upper()
    new_name = f"{base['name']}_COPY_{suffix}"
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "name": new_name,
        "description": f"Clone of {base['name']} — {base.get('description', '')}",
        "permissions": base["permissions"],
        "parent_role": base.get("parent_role") or base["name"],
        "created_at": now_iso(),
        "created_by": user["id"],
    }
    await db.roles.insert_one(doc)
    await log_audit(user, "role.clone", "role", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.delete("/roles/{role_id}")
async def delete_role(role_id: str, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Forbidden")
    if role_id.startswith("system:"):
        raise HTTPException(status_code=400, detail="Cannot delete system role")
    role = await db.roles.find_one({"id": role_id, "tenant_id": user["tenant_id"]})
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    # block delete if assigned to users
    in_use = await db.users.count_documents({"tenant_id": user["tenant_id"], "role": role["name"]})
    if in_use > 0:
        raise HTTPException(status_code=400, detail=f"Role assigned to {in_use} user(s) — reassign first")
    await db.roles.delete_one({"id": role_id})
    await log_audit(user, "role.delete", "role", role_id, prev=sanitize_doc(role), request=request)
    return {"ok": True}


# ---------- Delegation endpoints ----------
@api.get("/delegations")
async def list_delegations(user: dict = Depends(require_approved)):
    q = {"tenant_id": user.get("tenant_id")}
    if user["role"] != "ORG_ADMIN":
        q["$or"] = [{"delegator_user_id": user["id"]}, {"delegate_user_id": user["id"]}]
    items = await db.delegations.find(q).sort("created_at", -1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/delegations")
async def create_delegation(body: DelegationCreate, request: Request, user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    delegate = await db.users.find_one({"id": body.delegate_user_id, "tenant_id": user["tenant_id"]})
    if not delegate:
        raise HTTPException(status_code=404, detail="Delegate user not found in tenant")
    if delegate["id"] == user["id"]:
        raise HTTPException(status_code=400, detail="Cannot delegate to yourself")
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "delegator_user_id": user["id"],
        "delegator_email": user["email"],
        "delegator_role": user["role"],
        "delegate_user_id": delegate["id"],
        "delegate_email": delegate["email"],
        "delegate_role": delegate["role"],
        "entity_types": body.entity_types or [],
        "start_date": body.start_date,
        "end_date": body.end_date,
        "permanent": body.permanent,
        "reason": body.reason,
        "active": True,
        "created_at": now_iso(),
    }
    await db.delegations.insert_one(doc)
    await notify(delegate["id"], title="Approval delegation assigned",
                  body=f"{user.get('full_name') or user['email']} delegated their approvals to you.",
                  link="/org/delegations", kind="info", tenant_id=user["tenant_id"])
    await log_audit(user, "delegation.create", "delegation", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/delegations/{did}/revoke")
async def revoke_delegation(did: str, request: Request, user: dict = Depends(require_approved)):
    d = await db.delegations.find_one({"id": did, "tenant_id": user.get("tenant_id")})
    if not d:
        raise HTTPException(status_code=404, detail="Delegation not found")
    if d["delegator_user_id"] != user["id"] and user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Only the delegator or Org Admin can revoke")
    await db.delegations.update_one({"id": did}, {"$set": {"active": False, "revoked_at": now_iso(), "revoked_by": user["id"]}})
    await log_audit(user, "delegation.revoke", "delegation", did, request=request)
    return {"ok": True}


# ---------- Security policy ----------
@api.get("/security/policy")
async def get_security_policy(user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Forbidden")
    pol = await _get_policy(user.get("tenant_id"))
    return pol


@api.put("/security/policy")
async def update_security_policy(body: SecurityPolicyUpdate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Only Org Admin can update security policy")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    update = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    update["updated_at"] = now_iso()
    update["tenant_id"] = user["tenant_id"]
    existing = await db.security_policies.find_one({"tenant_id": user["tenant_id"]})
    if existing:
        await db.security_policies.update_one({"tenant_id": user["tenant_id"]}, {"$set": update})
    else:
        await db.security_policies.insert_one({"id": str(uuid.uuid4()), "created_at": now_iso(), **update})
    await log_audit(user, "security_policy.update", "security_policy", user["tenant_id"], prev=existing and sanitize_doc(existing), new=update, request=request)
    return await _get_policy(user["tenant_id"])


# ---------- Sessions ----------
@api.get("/sessions/me")
async def my_sessions(user: dict = Depends(get_current_user)):
    items = await db.user_sessions.find({"user_id": user["id"], "revoked": False}).sort("last_active_at", -1).to_list(50)
    return [sanitize_doc(i) for i in items]


@api.get("/sessions")
async def list_tenant_sessions(user: dict = Depends(require_approved), active_only: bool = True):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if active_only:
        q["revoked"] = False
    items = await db.user_sessions.find(q).sort("last_active_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sessions/{sid}/revoke")
async def revoke_session(sid: str, request: Request, user: dict = Depends(require_approved)):
    sess = await db.user_sessions.find_one({"id": sid})
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    # Owner or Org Admin (same tenant)
    if sess["user_id"] != user["id"] and not (user["role"] == "ORG_ADMIN" and sess.get("tenant_id") == user.get("tenant_id")):
        raise HTTPException(status_code=403, detail="Forbidden")
    await db.user_sessions.update_one({"id": sid}, {"$set": {"revoked": True, "revoked_at": now_iso(), "revoked_by": user["id"]}})
    await log_audit(user, "session.revoke", "session", sid, request=request)
    return {"ok": True}


# ---------- Login audit ----------
@api.get("/security/login-audit")
async def login_audit(user: dict = Depends(require_approved), limit: int = 200, success: Optional[bool] = None):
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {} if user["role"] == "SUPER_ADMIN" else {"tenant_id": user["tenant_id"]}
    if success is not None:
        q["success"] = success
    items = await db.login_events.find(q).sort("created_at", -1).to_list(limit)
    return [sanitize_doc(i) for i in items]


# ---------- Password change w/ policy + history ----------
@api.post("/auth/change-password")
async def change_password(body: PasswordChangeRequest, request: Request, user: dict = Depends(get_current_user)):
    if not verify_password(body.current_password, user["password_hash"]):
        raise HTTPException(status_code=400, detail="Current password incorrect")
    pol = await _get_policy(user.get("tenant_id"))
    err = _validate_password(body.new_password, pol)
    if err:
        raise HTTPException(status_code=400, detail=err)
    # history check
    hist = user.get("password_history", [])
    for old_hash in hist[-int(pol.get("password_history_count", 0)):]:
        if verify_password(body.new_password, old_hash):
            raise HTTPException(status_code=400, detail="Password was used recently — choose a different one")
    new_hash = hash_password(body.new_password)
    new_hist = (hist + [user["password_hash"]])[-10:]  # cap history at 10
    await db.users.update_one({"id": user["id"]}, {"$set": {
        "password_hash": new_hash,
        "password_history": new_hist,
        "password_changed_at": now_iso(),
        "must_change_password": False,
    }})
    await log_audit(user, "password.change", "user", user["id"], request=request)
    return {"ok": True}


@api.get("/org/users")
async def list_org_users(user: dict = Depends(require_approved)):
    """Lightweight directory used by delegation/role assignment UIs."""
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.users.find({"tenant_id": user.get("tenant_id")}).to_list(500)
    return [{"id": u["id"], "email": u["email"], "full_name": u.get("full_name"), "role": u["role"],
              "account_status": u.get("account_status"), "mfa_enabled": u.get("mfa_enabled", False),
              "price_access": u.get("price_access", False)}
             for u in items]


# ===========================================================================
# End Phase 1.5
# ===========================================================================


# ===========================================================================
# Super Admin Platform Console — Batch 1..5
# ===========================================================================

# ---------- Subscription plans ----------
class PlanCreate(BaseModel):
    name: str
    code: str
    monthly_price: float = 0
    yearly_price: float = 0
    currency: str = "INR"
    trial_days: int = 14
    max_users: int = 0      # 0 = unlimited
    max_orders: int = 0
    features: List[str] = []
    description: Optional[str] = None
    active: bool = True


class PlanAssign(BaseModel):
    plan_code: str
    billing_cycle: Literal["MONTHLY", "YEARLY", "TRIAL"] = "MONTHLY"
    trial_ends: Optional[str] = None


@api.get("/admin/plans")
async def list_plans(_: dict = Depends(require_super_admin)):
    items = await db.subscription_plans.find().sort("monthly_price", 1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/plans")
async def create_plan(body: PlanCreate, request: Request, user: dict = Depends(require_super_admin)):
    if await db.subscription_plans.find_one({"code": body.code}):
        raise HTTPException(status_code=400, detail="Plan code already exists")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "created_at": now_iso()}
    await db.subscription_plans.insert_one(doc)
    await log_audit(user, "plan.create", "plan", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.put("/admin/plans/{plan_id}")
async def update_plan(plan_id: str, body: PlanCreate, request: Request, user: dict = Depends(require_super_admin)):
    prev = await db.subscription_plans.find_one({"id": plan_id})
    if not prev:
        raise HTTPException(status_code=404, detail="Plan not found")
    update = {**body.model_dump(), "updated_at": now_iso()}
    await db.subscription_plans.update_one({"id": plan_id}, {"$set": update})
    await log_audit(user, "plan.update", "plan", plan_id, prev=sanitize_doc(prev), new=update, request=request)
    return await db.subscription_plans.find_one({"id": plan_id}, {"_id": 0})


@api.delete("/admin/plans/{plan_id}")
async def delete_plan(plan_id: str, request: Request, user: dict = Depends(require_super_admin)):
    res = await db.subscription_plans.delete_one({"id": plan_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Plan not found")
    await log_audit(user, "plan.delete", "plan", plan_id, request=request)
    return {"ok": True}


@api.post("/admin/tenants/{tenant_id}/subscription")
async def assign_plan(tenant_id: str, body: PlanAssign, request: Request, user: dict = Depends(require_super_admin)):
    plan = await db.subscription_plans.find_one({"code": body.plan_code})
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    now = datetime.now(timezone.utc)
    if body.billing_cycle == "TRIAL":
        ends = (now + timedelta(days=plan.get("trial_days", 14))).isoformat()
    elif body.billing_cycle == "YEARLY":
        ends = (now + timedelta(days=365)).isoformat()
    else:
        ends = (now + timedelta(days=30)).isoformat()
    sub = {
        "tenant_id": tenant_id,
        "plan_code": plan["code"],
        "plan_name": plan["name"],
        "billing_cycle": body.billing_cycle,
        "amount": plan["yearly_price"] if body.billing_cycle == "YEARLY" else plan["monthly_price"],
        "currency": plan.get("currency", "INR"),
        "status": "TRIALING" if body.billing_cycle == "TRIAL" else "ACTIVE",
        "started_at": now.isoformat(),
        "current_period_ends": body.trial_ends or ends,
        "auto_renew": True,
    }
    await db.tenants.update_one({"id": tenant_id}, {"$set": {"subscription": sub, "updated_at": now_iso()}})
    await log_audit(user, "subscription.assign", "tenant", tenant_id, new=sub, request=request)
    return sub


@api.post("/admin/tenants/{tenant_id}/subscription/cancel")
async def cancel_subscription(tenant_id: str, request: Request, user: dict = Depends(require_super_admin)):
    await db.tenants.update_one({"id": tenant_id}, {"$set": {"subscription.status": "CANCELLED", "subscription.cancelled_at": now_iso()}})
    await log_audit(user, "subscription.cancel", "tenant", tenant_id, request=request)
    return {"ok": True}


# ---------- Tenant lifecycle actions ----------
@api.post("/admin/tenants/{tenant_id}/impersonate")
async def impersonate(tenant_id: str, request: Request, user: dict = Depends(require_super_admin)):
    """Issue a short-lived support token scoped to the tenant's Org Admin (read-mostly).
    The token is a normal JWT signed with the Org Admin's identity + an `impersonator` claim
    so every action they take is auditable."""
    org_admin = await db.users.find_one({"tenant_id": tenant_id, "role": "ORG_ADMIN", "account_status": "APPROVED"})
    if not org_admin:
        raise HTTPException(status_code=404, detail="Tenant has no Org Admin")
    payload = {
        "sub": org_admin["id"],
        "email": org_admin["email"],
        "role": org_admin["role"],
        "tenant_id": tenant_id,
        "type": "access",
        "impersonator": user["email"],
        "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
    }
    token = jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)
    await log_audit(user, "tenant.impersonate", "tenant", tenant_id,
                    new={"impersonated_user": org_admin["email"], "duration_minutes": 30}, request=request)
    return {"token": token, "as_user": org_admin["email"], "expires_in_minutes": 30}


@api.delete("/admin/tenants/{tenant_id}")
async def delete_tenant(tenant_id: str, request: Request, user: dict = Depends(require_super_admin)):
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    # Soft delete by marking REJECTED + deleted_at; do not destroy data
    await db.tenants.update_one({"id": tenant_id}, {"$set": {"status": "REJECTED", "deleted_at": now_iso()}})
    await db.users.update_many({"tenant_id": tenant_id}, {"$set": {"account_status": "SUSPENDED"}})
    await log_audit(user, "tenant.delete", "tenant", tenant_id, prev=sanitize_doc(tenant), request=request)
    return {"ok": True}


@api.get("/admin/tenants/{tenant_id}/export")
async def export_tenant(tenant_id: str, user: dict = Depends(require_super_admin)):
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    snapshot = {
        "tenant": sanitize_doc(tenant),
        "users": [sanitize_doc(u) | {"password_hash": "***"} for u in await db.users.find({"tenant_id": tenant_id}).to_list(2000)],
        "items": [sanitize_doc(i) for i in await db.items.find({"tenant_id": tenant_id}).to_list(2000)],
        "warehouses": [sanitize_doc(i) for i in await db.warehouses.find({"tenant_id": tenant_id}).to_list(500)],
        "purchase_orders": [sanitize_doc(i) for i in await db.purchase_orders.find({"tenant_id": tenant_id}).to_list(5000)],
        "invoices": [sanitize_doc(i) for i in await db.invoices.find({"tenant_id": tenant_id}).to_list(5000)],
        "exported_at": now_iso(),
        "exported_by": user["email"],
    }
    return snapshot


# ---------- Platform KPI dashboard ----------
@api.get("/admin/platform-kpis")
async def platform_kpis(_: dict = Depends(require_super_admin)):
    now = datetime.now(timezone.utc)
    today_iso = now.date().isoformat()

    total_orgs = await db.tenants.count_documents({})
    active_orgs = await db.tenants.count_documents({"status": "APPROVED"})
    trial_orgs = await db.tenants.count_documents({"subscription.status": "TRIALING"})
    suspended_orgs = await db.tenants.count_documents({"status": "SUSPENDED"})
    pending_orgs = await db.tenants.count_documents({"status": "PENDING_APPROVAL"})
    expired_orgs = await db.tenants.count_documents({"subscription.status": "CANCELLED"})

    # Per-portal tenant counts (portal is inferred from primary user roles)
    org_admin_tenant_ids = set(filter(None, await db.users.distinct("tenant_id", {"role": "ORG_ADMIN"})))
    vendor_tenant_ids = set(filter(None, await db.users.distinct("tenant_id", {"role": {"$in": ["VENDOR_ADMIN", "VENDOR"]}})))
    distributor_tenant_ids = set(filter(None, await db.users.distinct("tenant_id", {"role": "DISTRIBUTOR"})))
    portals = {
        "organizations": len(org_admin_tenant_ids),
        "vendors": len(vendor_tenant_ids),
        "distributors": len(distributor_tenant_ids),
    }

    total_users = await db.users.count_documents({})
    total_vendors = await db.tenants.count_documents({"kind": "vendor"}) if await db.tenants.count_documents({"kind": "vendor"}) else await db.users.count_documents({"role": "VENDOR_ADMIN"})
    total_buyers = await db.users.count_documents({"role": "BUYER"})
    total_products = await db.catalog.count_documents({})
    total_orders = await db.orders.count_documents({}) if "orders" in await db.list_collection_names() else 0

    # Revenue from active subscriptions
    mrr = 0.0
    arr = 0.0
    async for t in db.tenants.find({"subscription.status": "ACTIVE"}):
        sub = t.get("subscription") or {}
        if sub.get("billing_cycle") == "MONTHLY":
            mrr += sub.get("amount", 0)
            arr += sub.get("amount", 0) * 12
        elif sub.get("billing_cycle") == "YEARLY":
            mrr += sub.get("amount", 0) / 12
            arr += sub.get("amount", 0)

    today_revenue = mrr / 30  # simple daily-average proxy

    # Renewals due in next 7 days
    in_7 = (now + timedelta(days=7)).isoformat()
    renewals_due = await db.tenants.count_documents({"subscription.current_period_ends": {"$lte": in_7, "$gte": today_iso}})

    ai_today = await db.ai_usage.count_documents({"created_at": {"$gte": today_iso}}) if "ai_usage" in await db.list_collection_names() else 0
    api_today = await db.api_calls.count_documents({"created_at": {"$gte": today_iso}}) if "api_calls" in await db.list_collection_names() else 0
    active_sessions = await db.user_sessions.count_documents({"revoked": False, "expires_at": {"$gte": now.isoformat()}})

    # Mocked / coarse health
    storage_usage_mb = await db.audit_log.estimated_document_count() * 0.5  # rough proxy
    server_health = "OK"
    payment_success_rate = 98.4  # MOCKED

    # Recent activities
    recent_activity = [sanitize_doc(a) for a in await db.audit_log.find().sort("created_at", -1).to_list(8)]

    return {
        "orgs": {"total": total_orgs, "active": active_orgs, "trial": trial_orgs,
                  "suspended": suspended_orgs, "pending": pending_orgs, "expired": expired_orgs},
        "portals": portals,
        "users": {"total": total_users, "vendors": total_vendors, "buyers": total_buyers},
        "marketplace": {"products": total_products, "orders": total_orders},
        "revenue": {"mrr": round(mrr, 2), "arr": round(arr, 2), "today": round(today_revenue, 2)},
        "renewals_due_7d": renewals_due,
        "ai_requests_today": ai_today,
        "api_calls_today": api_today,
        "active_sessions": active_sessions,
        "storage_usage_mb": round(storage_usage_mb, 1),
        "server_health": server_health,
        "payment_success_rate": payment_success_rate,
        "recent_activity": recent_activity,
        "as_of": now.isoformat(),
    }


# ---------- Generic Master CRUD (Categories, Brands, Sizes, Finishes, etc.) ----------
PLATFORM_MASTERS = {
    "categories": "marketplace_categories",
    "brands": "marketplace_brands",
    "manufacturers": "marketplace_manufacturers",
    "sizes": "master_sizes",
    "finishes": "master_finishes",
    "materials": "master_materials",
    "colors": "master_colors",
    "patterns": "master_patterns",
    "units": "master_units",
    "tax_codes": "master_tax_codes",
    "hsn_codes": "master_hsn_codes",
    "banners": "marketplace_banners",
}


class MasterEntry(BaseModel):
    name: str
    code: Optional[str] = None
    description: Optional[str] = None
    meta: Optional[dict] = None
    active: bool = True


@api.get("/admin/masters/{kind}")
async def list_masters(kind: str, _: dict = Depends(require_super_admin)):
    coll = PLATFORM_MASTERS.get(kind)
    if not coll:
        raise HTTPException(status_code=400, detail="Unknown master kind")
    items = await db[coll].find().sort("name", 1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/masters/{kind}")
async def create_master(kind: str, body: MasterEntry, request: Request, user: dict = Depends(require_super_admin)):
    coll = PLATFORM_MASTERS.get(kind)
    if not coll:
        raise HTTPException(status_code=400, detail="Unknown master kind")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "kind": kind, "created_at": now_iso()}
    await db[coll].insert_one(doc)
    await log_audit(user, f"master.{kind}.create", kind, doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.put("/admin/masters/{kind}/{item_id}")
async def update_master(kind: str, item_id: str, body: MasterEntry, request: Request, user: dict = Depends(require_super_admin)):
    coll = PLATFORM_MASTERS.get(kind)
    if not coll:
        raise HTTPException(status_code=400, detail="Unknown master kind")
    await db[coll].update_one({"id": item_id}, {"$set": {**body.model_dump(), "updated_at": now_iso()}})
    await log_audit(user, f"master.{kind}.update", kind, item_id, request=request)
    return await db[coll].find_one({"id": item_id}, {"_id": 0})


@api.delete("/admin/masters/{kind}/{item_id}")
async def delete_master(kind: str, item_id: str, request: Request, user: dict = Depends(require_super_admin)):
    coll = PLATFORM_MASTERS.get(kind)
    if not coll:
        raise HTTPException(status_code=400, detail="Unknown master kind")
    await db[coll].delete_one({"id": item_id})
    await log_audit(user, f"master.{kind}.delete", kind, item_id, request=request)
    return {"ok": True}


# ---------- Marketplace product moderation ----------
@api.get("/admin/marketplace/products")
async def admin_list_products(status: Optional[str] = None, _: dict = Depends(require_super_admin)):
    q = {}
    if status:
        q["moderation_status"] = status
    items = await db.catalog.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/marketplace/products/{pid}/moderate")
async def moderate_product(pid: str, body: ApprovalAction, request: Request, user: dict = Depends(require_super_admin)):
    new_status = "APPROVED" if body.action == "APPROVE" else "REJECTED"
    await db.catalog.update_one({"id": pid}, {"$set": {"moderation_status": new_status, "moderated_by": user["email"], "moderated_at": now_iso()}})
    await log_audit(user, f"product.{new_status.lower()}", "product", pid, request=request)
    return {"ok": True, "status": new_status}


@api.get("/admin/marketplace/reviews")
async def admin_list_reviews(_: dict = Depends(require_super_admin)):
    items = await db.marketplace_reviews.find().sort("created_at", -1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/marketplace/reviews/{rid}/moderate")
async def moderate_review(rid: str, body: ApprovalAction, request: Request, user: dict = Depends(require_super_admin)):
    new_status = "APPROVED" if body.action == "APPROVE" else "REJECTED"
    await db.marketplace_reviews.update_one({"id": rid}, {"$set": {"status": new_status}})
    await log_audit(user, f"review.{new_status.lower()}", "review", rid, request=request)
    return {"ok": True}


# ---------- AI Center ----------
class AIModelEntry(BaseModel):
    name: str
    provider: str
    model_id: str
    enabled: bool = True
    cost_per_1k_tokens: float = 0
    description: Optional[str] = None


class AIPromptEntry(BaseModel):
    title: str
    module: str  # procurement/inventory/finance/sales/mfg
    template: str
    description: Optional[str] = None
    active: bool = True


@api.get("/admin/ai/models")
async def list_ai_models(_: dict = Depends(require_super_admin)):
    items = await db.ai_models.find().sort("name", 1).to_list(100)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/ai/models")
async def create_ai_model(body: AIModelEntry, user: dict = Depends(require_super_admin), request: Request = None):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "created_at": now_iso()}
    await db.ai_models.insert_one(doc)
    await log_audit(user, "ai_model.create", "ai_model", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.put("/admin/ai/models/{mid}")
async def update_ai_model(mid: str, body: AIModelEntry, user: dict = Depends(require_super_admin)):
    await db.ai_models.update_one({"id": mid}, {"$set": body.model_dump()})
    return await db.ai_models.find_one({"id": mid}, {"_id": 0})


@api.delete("/admin/ai/models/{mid}")
async def delete_ai_model(mid: str, user: dict = Depends(require_super_admin)):
    await db.ai_models.delete_one({"id": mid})
    return {"ok": True}


@api.get("/admin/ai/prompts")
async def list_ai_prompts(_: dict = Depends(require_super_admin)):
    items = await db.ai_prompts.find().sort("module", 1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/ai/prompts")
async def create_ai_prompt(body: AIPromptEntry, user: dict = Depends(require_super_admin)):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "created_at": now_iso()}
    await db.ai_prompts.insert_one(doc)
    return sanitize_doc(doc)


@api.delete("/admin/ai/prompts/{pid}")
async def delete_ai_prompt(pid: str, user: dict = Depends(require_super_admin)):
    await db.ai_prompts.delete_one({"id": pid})
    return {"ok": True}


@api.get("/admin/ai/usage")
async def ai_usage(_: dict = Depends(require_super_admin), limit: int = 200):
    items = await db.ai_usage.find().sort("created_at", -1).to_list(limit)
    return [sanitize_doc(i) for i in items]


@api.get("/admin/ai/credits")
async def ai_credits(_: dict = Depends(require_super_admin)):
    items = await db.ai_credits.find().to_list(500)
    return [sanitize_doc(i) for i in items]


class AICreditAlloc(BaseModel):
    tenant_id: str
    credits: int


@api.post("/admin/ai/credits/allocate")
async def allocate_credits(body: AICreditAlloc, user: dict = Depends(require_super_admin)):
    existing = await db.ai_credits.find_one({"tenant_id": body.tenant_id})
    if existing:
        await db.ai_credits.update_one({"tenant_id": body.tenant_id}, {"$inc": {"balance": body.credits},
                                                                       "$set": {"updated_at": now_iso()}})
    else:
        await db.ai_credits.insert_one({"id": str(uuid.uuid4()), "tenant_id": body.tenant_id,
                                          "balance": body.credits, "created_at": now_iso()})
    return {"ok": True}


# ---------- Notification templates ----------
class NotificationTemplate(BaseModel):
    code: str           # e.g. invoice_overdue
    channel: Literal["EMAIL", "SMS", "WHATSAPP", "PUSH", "INAPP"]
    subject: Optional[str] = None
    body: str
    variables: List[str] = []
    active: bool = True


@api.get("/admin/notifications/templates")
async def list_templates(channel: Optional[str] = None, _: dict = Depends(require_super_admin)):
    q = {"channel": channel} if channel else {}
    items = await db.notification_templates.find(q).sort("code", 1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/notifications/templates")
async def create_template(body: NotificationTemplate, user: dict = Depends(require_super_admin)):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "created_at": now_iso()}
    await db.notification_templates.insert_one(doc)
    return sanitize_doc(doc)


@api.put("/admin/notifications/templates/{tid}")
async def update_template(tid: str, body: NotificationTemplate, user: dict = Depends(require_super_admin)):
    await db.notification_templates.update_one({"id": tid}, {"$set": body.model_dump()})
    return await db.notification_templates.find_one({"id": tid}, {"_id": 0})


@api.delete("/admin/notifications/templates/{tid}")
async def delete_template(tid: str, user: dict = Depends(require_super_admin)):
    await db.notification_templates.delete_one({"id": tid})
    return {"ok": True}


# ---------- CMS pages ----------
class CMSPage(BaseModel):
    slug: str
    title: str
    content: str
    kind: Literal["LANDING", "BLOG", "FAQ", "HELP", "ANNOUNCEMENT", "RELEASE", "PRIVACY", "TERMS"]
    published: bool = True


@api.get("/admin/cms")
async def list_cms(kind: Optional[str] = None, _: dict = Depends(require_super_admin)):
    q = {"kind": kind} if kind else {}
    items = await db.cms_pages.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/cms")
async def create_cms(body: CMSPage, user: dict = Depends(require_super_admin)):
    if await db.cms_pages.find_one({"slug": body.slug}):
        raise HTTPException(status_code=400, detail="Slug already in use")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "created_at": now_iso(), "author": user["email"]}
    await db.cms_pages.insert_one(doc)
    return sanitize_doc(doc)


@api.put("/admin/cms/{pid}")
async def update_cms(pid: str, body: CMSPage, user: dict = Depends(require_super_admin)):
    await db.cms_pages.update_one({"id": pid}, {"$set": {**body.model_dump(), "updated_at": now_iso()}})
    return await db.cms_pages.find_one({"id": pid}, {"_id": 0})


@api.delete("/admin/cms/{pid}")
async def delete_cms(pid: str, user: dict = Depends(require_super_admin)):
    await db.cms_pages.delete_one({"id": pid})
    return {"ok": True}


# ---------- Support Center (tickets / KB / feature requests) ----------
class TicketCreate(BaseModel):
    subject: str
    body: str
    priority: Literal["LOW", "MEDIUM", "HIGH", "URGENT"] = "MEDIUM"
    category: Optional[str] = None  # bug / feature / question / billing


@api.get("/admin/support/tickets")
async def list_tickets(status: Optional[str] = None, _: dict = Depends(require_super_admin)):
    q = {"status": status} if status else {}
    items = await db.support_tickets.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/support/tickets")
async def submit_ticket(body: TicketCreate, request: Request, user: dict = Depends(require_approved)):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()),
            "tenant_id": user.get("tenant_id"), "submitted_by": user["email"],
            "status": "OPEN", "created_at": now_iso()}
    await db.support_tickets.insert_one(doc)
    return sanitize_doc(doc)


@api.post("/admin/support/tickets/{tid}/status")
async def update_ticket_status(tid: str, status: str, user: dict = Depends(require_super_admin)):
    await db.support_tickets.update_one({"id": tid}, {"$set": {"status": status, "updated_at": now_iso(), "updated_by": user["email"]}})
    return {"ok": True}


# ---------- Platform Monitoring (largely synthesized; integrate real metrics later) ----------
@api.get("/admin/monitoring/snapshot")
async def monitoring_snapshot(_: dict = Depends(require_super_admin)):
    now = datetime.now(timezone.utc)
    one_hr_ago = (now - timedelta(hours=1)).isoformat()
    api_calls_1h = await db.audit_log.count_documents({"created_at": {"$gte": one_hr_ago}})
    error_logs_24h = await db.integration_logs.count_documents({"kind": "ERROR"}) if "integration_logs" in await db.list_collection_names() else 0
    return {
        "api": {"calls_last_hour": api_calls_1h, "p95_ms": 142, "p99_ms": 318, "error_rate": 0.6},  # MOCKED p95/p99
        "server": {"cpu": 24.5, "memory": 62.1, "disk": 71.3, "uptime_hours": 168},                  # MOCKED
        "database": {"connections": 28, "slow_queries_5m": 0, "size_mb": 412},                       # MOCKED size
        "queues": {"jobs_pending": 0, "jobs_failed": 0, "workers": 4},                               # MOCKED
        "errors_24h": error_logs_24h,
        "security_alerts": await db.login_events.count_documents({"success": False, "created_at": {"$gte": (now - timedelta(hours=24)).isoformat()}}),
        "as_of": now.isoformat(),
    }


# ---------- Global Settings ----------
class GlobalSettingUpdate(BaseModel):
    key: str
    value: dict


@api.get("/admin/settings")
async def list_settings(_: dict = Depends(require_super_admin)):
    items = await db.platform_settings.find().to_list(200)
    return {i["key"]: i.get("value") for i in items}


@api.put("/admin/settings/{key}")
async def set_setting(key: str, payload: dict, user: dict = Depends(require_super_admin)):
    await db.platform_settings.update_one(
        {"key": key},
        {"$set": {"key": key, "value": payload, "updated_at": now_iso(), "updated_by": user["email"]}},
        upsert=True,
    )
    return {"ok": True}


# ---------- Reports (CSV-friendly raw exports) ----------
@api.get("/admin/reports/{kind}")
async def report(kind: str, _: dict = Depends(require_super_admin)):
    if kind == "revenue":
        rows = []
        async for t in db.tenants.find({"subscription": {"$exists": True}}):
            s = t.get("subscription") or {}
            rows.append({"tenant": t.get("name"), "plan": s.get("plan_name"),
                          "cycle": s.get("billing_cycle"), "amount": s.get("amount"),
                          "status": s.get("status"), "renews": s.get("current_period_ends")})
        return rows
    if kind == "subscriptions":
        rows = []
        async for t in db.tenants.find({}):
            s = t.get("subscription") or {}
            rows.append({"tenant": t["name"], "slug": t["slug"], "status": t["status"],
                          "subscription_status": s.get("status"), "plan": s.get("plan_name")})
        return rows
    if kind == "org_growth":
        rows = await db.tenants.find().sort("created_at", 1).to_list(2000)
        return [{"name": t["name"], "created_at": t["created_at"], "status": t["status"]} for t in rows]
    if kind == "user_growth":
        rows = await db.users.find().sort("created_at", 1).to_list(5000)
        return [{"email": u["email"], "role": u["role"], "created_at": u.get("created_at"), "status": u.get("account_status")} for u in rows]
    if kind == "marketplace":
        return [sanitize_doc(p) for p in await db.catalog.find().to_list(2000)]
    if kind == "ai_usage":
        return [sanitize_doc(p) for p in await db.ai_usage.find().sort("created_at", -1).to_list(2000)]
    if kind == "api_usage":
        return [sanitize_doc(p) for p in await db.audit_log.find().sort("created_at", -1).to_list(500)]
    raise HTTPException(status_code=400, detail="Unknown report kind")


# ---------- Login activity (last login banner) ----------
@api.get("/auth/login-activity")
async def my_login_activity(user: dict = Depends(get_current_user)):
    events = await db.login_events.find({"user_id": user["id"]}).sort("created_at", -1).to_list(5)
    last_success = next((e for e in events if e.get("success")), None)
    failures = [e for e in events if not e.get("success")][:3]
    return {"last_success": sanitize_doc(last_success) if last_success else None,
            "recent_failures": [sanitize_doc(f) for f in failures]}


# ---------- Integrations registry (platform-level) ----------
class IntegrationConfig(BaseModel):
    kind: str          # stripe, twilio, sendgrid, whatsapp, maps, sap, tally
    name: str
    config: dict       # arbitrary keys; NEVER log secrets to audit
    active: bool = True
    # Scope: which roles + specific users can USE this integration.
    # Empty allowed_roles = no role wildcard (Super Admin always has access).
    # Empty allowed_user_ids = all users of the allowed_roles get access.
    allowed_roles: List[str] = []
    allowed_user_ids: List[str] = []


@api.get("/admin/integrations")
async def list_integrations(_: dict = Depends(require_super_admin)):
    items = await db.platform_integrations.find().to_list(100)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/integrations")
async def upsert_integration(body: IntegrationConfig, user: dict = Depends(require_super_admin)):
    payload = body.model_dump()
    existing = await db.platform_integrations.find_one({"kind": body.kind})
    if existing:
        await db.platform_integrations.update_one({"id": existing["id"]}, {"$set": {**payload, "updated_at": now_iso()}})
        return sanitize_doc(await db.platform_integrations.find_one({"id": existing["id"]}))
    doc = {**payload, "id": str(uuid.uuid4()), "created_at": now_iso()}
    await db.platform_integrations.insert_one(doc)
    return sanitize_doc(doc)


@api.get("/admin/integrations/scope-options")
async def integration_scope_options(_: dict = Depends(require_super_admin)):
    """Return the roles + users lists to populate the Super Admin scoping UI."""
    # Static role registry (avoid depending on tenant-specific role docs)
    role_codes = sorted({r for r in [
        "SUPER_ADMIN", "ORG_ADMIN",
        "PROCUREMENT_MANAGER", "PURCHASE_MANAGER", "PURCHASE_EXECUTIVE",
        "FINANCE_MANAGER", "ACCOUNTS_EXECUTIVE",
        "SALES_MANAGER", "SALES_EXECUTIVE", "SALES_COORDINATOR", "SALES_MARKETING_MANAGER",
        "STORE_MANAGER", "WAREHOUSE_MANAGER", "INVENTORY_MANAGER",
        "PRODUCTION_MANAGER", "QC_MANAGER",
        "DISPATCH_MANAGER", "DISPATCH_EXECUTIVE",
        "DEALER", "DISTRIBUTOR", "VENDOR", "BUYER", "CUSTOMER", "CA",
    ]})
    users_cur = db.users.find({}, {
        "_id": 0, "id": 1, "email": 1, "full_name": 1, "role": 1, "tenant_id": 1
    }).sort("email", 1)
    users = await users_cur.to_list(2000)
    tenants = {t["id"]: (t.get("branding", {}).get("company_name") or t.get("name")) for t in await db.tenants.find({}, {"_id": 0, "id": 1, "name": 1, "branding": 1}).to_list(200)}
    for u in users:
        u["tenant_name"] = tenants.get(u.get("tenant_id"))
    return {"roles": role_codes, "users": users}


@api.get("/me/integrations/access")
async def my_integration_access(user: dict = Depends(require_approved)):
    """Return which platform integrations the current user is allowed to use.
    Super Admin always sees all active integrations. Others see only integrations where
    their role ∈ allowed_roles AND (allowed_user_ids is empty OR their id ∈ allowed_user_ids).
    """
    items = await db.platform_integrations.find({"active": True}).to_list(100)
    result = []
    for it in items:
        allowed_roles = it.get("allowed_roles") or []
        allowed_ids = it.get("allowed_user_ids") or []
        if user["role"] == "SUPER_ADMIN":
            allowed = True
        elif user["role"] not in allowed_roles:
            allowed = False
        elif allowed_ids and user["id"] not in allowed_ids:
            allowed = False
        else:
            allowed = True
        if allowed:
            result.append({"kind": it["kind"], "name": it.get("name")})
    return {"integrations": result}


# ===========================================================================
# End Super Admin Platform Console
# ===========================================================================


# ===========================================================================
# Sales Manager — CRM, Quotations, Orders, Visits, Targets, Collections
# ===========================================================================

def _sales_role(user: dict) -> bool:
    return user["role"] in ("SALES_MANAGER", "SALES_EXECUTIVE", "SALES_COORDINATOR", "ORG_ADMIN", "DISTRIBUTOR", "VENDOR_ADMIN", "VENDOR_STAFF")


def _is_sales_manager_or_admin(user: dict) -> bool:
    return user["role"] in ("SALES_MANAGER", "ORG_ADMIN")


# ---------- Models ----------
class LeadCreate(BaseModel):
    name: str
    company: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    source: Optional[str] = None       # website, walk-in, referral, exhibition
    requirement: Optional[str] = None
    estimated_value: float = 0
    region: Optional[str] = None
    assigned_to: Optional[str] = None  # user id
    customer_type: Optional[str] = None  # builder/architect/designer/contractor/end


class LeadUpdate(BaseModel):
    name: Optional[str] = None
    company: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    stage: Optional[Literal["NEW", "QUALIFIED", "PROPOSAL", "NEGOTIATION", "WON", "LOST", "ARCHIVED"]] = None
    estimated_value: Optional[float] = None
    region: Optional[str] = None
    assigned_to: Optional[str] = None
    next_followup_at: Optional[str] = None
    notes_add: Optional[str] = None


class CustomerCreate(BaseModel):
    name: str
    kind: Literal["CUSTOMER", "BUILDER", "ARCHITECT", "DESIGNER", "CONTRACTOR", "END_USER"] = "CUSTOMER"
    phone: Optional[str] = None
    email: Optional[str] = None
    gst: Optional[str] = None
    address: Optional[str] = None
    region: Optional[str] = None
    credit_limit: float = 0
    credit_terms: Optional[str] = None  # e.g. "NET 30", "NET 60", "COD"
    notes: Optional[str] = None


class DealerCreate(BaseModel):
    name: str
    code: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    region: Optional[str] = None
    assigned_executive: Optional[str] = None


class QuotationLine(BaseModel):
    product: str
    qty: float
    unit: str = "box"
    unit_price: float
    discount_pct: float = 0


class QuotationCreate(BaseModel):
    customer_id: str
    lines: List[QuotationLine]
    valid_until: Optional[str] = None
    notes: Optional[str] = None


class SalesOrderCreate(BaseModel):
    customer_id: str
    quotation_id: Optional[str] = None
    lines: List[QuotationLine]
    warehouse_id: Optional[str] = None
    notes: Optional[str] = None


class VisitCreate(BaseModel):
    customer_id: Optional[str] = None
    lead_id: Optional[str] = None
    scheduled_at: Optional[str] = None
    purpose: Optional[str] = None


class VisitCheckin(BaseModel):
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    accuracy: Optional[float] = None
    notes: Optional[str] = None
    photo_url: Optional[str] = None


class TargetCreate(BaseModel):
    user_id: str
    period: str        # e.g. 2026-07 or 2026-Q3
    target_value: float
    incentive_rate_pct: float = 0


# ---------- Leads ----------
@api.get("/sales/leads")
async def list_leads(user: dict = Depends(require_approved), stage: Optional[str] = None, mine: bool = False):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if stage:
        q["stage"] = stage
    if mine or user["role"] == "SALES_EXECUTIVE":
        q["assigned_to"] = user["id"]
    items = await db.leads.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/leads")
async def create_lead(body: LeadCreate, request: Request, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "stage": "NEW", "created_by": user["id"], "created_at": now_iso(),
            "notes": [], "timeline": [{"at": now_iso(), "by": user["email"], "what": "Lead created"}]}
    if not doc["assigned_to"]:
        doc["assigned_to"] = user["id"]
    await db.leads.insert_one(doc)
    if doc["assigned_to"] != user["id"]:
        await notify(doc["assigned_to"], title="New lead assigned",
                      body=f"{doc['name']} ({doc.get('company') or '—'})", link="/sales/leads",
                      kind="info", tenant_id=user["tenant_id"])
    await log_audit(user, "lead.create", "lead", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.put("/sales/leads/{lid}")
async def update_lead(lid: str, body: LeadUpdate, request: Request, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    prev = await db.leads.find_one({"id": lid, "tenant_id": user["tenant_id"]})
    if not prev:
        raise HTTPException(status_code=404, detail="Lead not found")
    update = {k: v for k, v in body.model_dump(exclude_none=True).items() if k != "notes_add"}
    push = {}
    note_text = body.notes_add
    if note_text:
        push.setdefault("$push", {})["notes"] = {"at": now_iso(), "by": user["email"], "text": note_text}
    if body.stage and body.stage != prev.get("stage"):
        push.setdefault("$push", {}).setdefault("timeline", {"$each": []})
        push["$push"]["timeline"]["$each"].append({"at": now_iso(), "by": user["email"], "what": f"Stage → {body.stage}"})
    op = {"$set": {**update, "updated_at": now_iso()}}
    if push:
        op.update(push)
    await db.leads.update_one({"id": lid}, op)
    new = await db.leads.find_one({"id": lid})
    await log_audit(user, "lead.update", "lead", lid, prev=sanitize_doc(prev), new=sanitize_doc(new), request=request)
    if body.assigned_to and body.assigned_to != prev.get("assigned_to"):
        await notify(body.assigned_to, title="Lead assigned to you",
                      body=f"{new.get('name')} ({new.get('company') or '—'})", link="/sales/leads",
                      kind="info", tenant_id=user["tenant_id"])
    return sanitize_doc(new)


# ---------- Customers ----------
@api.get("/sales/customers")
async def list_customers(user: dict = Depends(require_approved), kind: Optional[str] = None):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if kind:
        q["kind"] = kind.upper()
    items = await db.customers.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/customers")
async def create_customer(body: CustomerCreate, request: Request, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "created_at": now_iso(), "created_by": user["id"], "outstanding": 0}
    await db.customers.insert_one(doc)
    await log_audit(user, "customer.create", "customer", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- Dealers ----------
@api.get("/sales/dealers")
async def list_dealers(user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.sales_dealers.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/dealers")
async def create_dealer(body: DealerCreate, request: Request, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "status": "ACTIVE", "outstanding": 0, "created_at": now_iso(), "created_by": user["id"]}
    await db.sales_dealers.insert_one(doc)
    await log_audit(user, "dealer.create", "dealer", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- Bulk upload endpoints (customers / vendors / dealers) ----------
def _bulk_role_allowed(user: dict, resource: str) -> bool:
    """Org Admin always allowed. Other roles check the granted permission list."""
    if user.get("role") == "ORG_ADMIN":
        return True
    # Sensible role defaults + per-tenant overrides via bulk_upload_permissions doc
    default_roles = {
        "customers": {"SALES_MANAGER"},
        "vendors": {"PROCUREMENT_MANAGER", "PURCHASE_MANAGER"},
        "dealers": {"SALES_MANAGER"},
    }.get(resource, set())
    if user.get("role") in default_roles:
        return True
    perms = None
    try:
        perms = asyncio.get_event_loop().run_until_complete(
            db.bulk_upload_permissions.find_one({"tenant_id": user.get("tenant_id")})
        )
    except Exception:
        perms = None
    return bool(perms and user.get("role") in (perms.get("permissions", {}).get(resource, []) or []))


@api.get("/sales/customers/template")
async def customers_template(_: dict = Depends(require_approved)):
    from fastapi.responses import PlainTextResponse
    csv = "name,kind,phone,email,gst,address,region,credit_limit,credit_terms,notes\n"
    csv += "Acme Ceramics,CUSTOMER,+91-9999999999,acme@example.com,29ABCDE1234F1Z5,\"Ahmedabad, GJ\",Gujarat,100000,NET 30,Preferred buyer\n"
    csv += "Skyline Builders,BUILDER,+91-9888888888,skyline@example.com,,\"Surat, GJ\",Gujarat,250000,NET 45,\n"
    return PlainTextResponse(csv, headers={"Content-Disposition": "attachment; filename=customers-template.csv"})


@api.post("/sales/customers/bulk")
async def bulk_upload_customers(body: dict, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        perms = await db.bulk_upload_permissions.find_one({"tenant_id": user["tenant_id"]}) or {}
        if user.get("role") not in (perms.get("permissions", {}).get("customers", []) or []):
            raise HTTPException(status_code=403, detail="Your role is not allowed to bulk-upload customers.")
    rows = body.get("customers") or []
    allowed_kinds = {"CUSTOMER", "BUILDER", "ARCHITECT", "DESIGNER", "CONTRACTOR", "END_USER"}
    created, skipped, errors = 0, 0, []
    for i, r in enumerate(rows, start=1):
        name = (r.get("name") or "").strip()
        if not name: errors.append({"row": i, "error": "name required"}); continue
        email = (r.get("email") or "").strip().lower() or None
        existing = await db.customers.find_one({"tenant_id": user["tenant_id"], "email": email}) if email else None
        if existing:
            skipped += 1; continue
        kind = (r.get("kind") or "CUSTOMER").strip().upper().replace(" ", "_")
        try:
            credit_limit = float(r.get("credit_limit") or 0)
        except (TypeError, ValueError):
            credit_limit = 0
        doc = {"id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
               "name": name,
               "kind": kind if kind in allowed_kinds else "CUSTOMER",
               "phone": (r.get("phone") or "").strip() or None,
               "email": email,
               "gst": (r.get("gst") or r.get("gst_number") or "").strip() or None,
               "address": (r.get("address") or r.get("billing_address") or "").strip() or None,
               "region": (r.get("region") or "").strip() or None,
               "credit_limit": credit_limit,
               "credit_terms": (r.get("credit_terms") or "").strip() or None,
               "notes": (r.get("notes") or "").strip() or None,
               "outstanding": 0, "created_at": now_iso(), "created_by": user["id"]}
        await db.customers.insert_one(doc)
        created += 1
    return {"created": created, "skipped_existing": skipped, "errors": errors, "total": len(rows)}


@api.get("/sales/dealers/template")
async def dealers_template(_: dict = Depends(require_approved)):
    from fastapi.responses import PlainTextResponse
    csv = "name,email,phone,region,gst_number,billing_address,credit_limit\n"
    csv += "Ashok Distributors,ashok@example.com,+91-9888888888,Gujarat,29XYZ1234F1Z5,\"Rajkot, GJ\",250000\n"
    return PlainTextResponse(csv, headers={"Content-Disposition": "attachment; filename=dealers-template.csv"})


@api.post("/sales/dealers/bulk")
async def bulk_upload_dealers(body: dict, user: dict = Depends(require_approved)):
    if user.get("role") not in ("ORG_ADMIN", "SALES_MANAGER"):
        perms = await db.bulk_upload_permissions.find_one({"tenant_id": user["tenant_id"]}) or {}
        if user.get("role") not in (perms.get("permissions", {}).get("dealers", []) or []):
            raise HTTPException(status_code=403, detail="Your role is not allowed to bulk-upload dealers.")
    rows = body.get("dealers") or []
    created, skipped, errors = 0, 0, []
    for i, r in enumerate(rows, start=1):
        if not r.get("name"): errors.append({"row": i, "error": "name required"}); continue
        existing = await db.sales_dealers.find_one({"tenant_id": user["tenant_id"], "email": r.get("email")}) if r.get("email") else None
        if existing: skipped += 1; continue
        doc = {"id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], **r,
               "status": "ACTIVE", "outstanding": 0, "created_at": now_iso(), "created_by": user["id"]}
        await db.sales_dealers.insert_one(doc)
        created += 1
    return {"created": created, "skipped_existing": skipped, "errors": errors, "total": len(rows)}


@api.get("/org/vendors/template")
async def vendors_template(_: dict = Depends(require_approved)):
    from fastapi.responses import PlainTextResponse
    csv = "name,contact_person,email,phone,gst_number,pan_number,address,payment_terms\n"
    csv += "Bravo Ceramics Pvt Ltd,Amit Shah,amit@bravo.com,+91-9777777777,24BRAVO1234F1Z5,ABCDE1234F,\"Morbi, GJ\",Net 30\n"
    return PlainTextResponse(csv, headers={"Content-Disposition": "attachment; filename=vendors-template.csv"})


@api.post("/org/vendors/bulk")
async def bulk_upload_vendors(body: dict, user: dict = Depends(require_approved)):
    if user.get("role") not in ("ORG_ADMIN", "PROCUREMENT_MANAGER", "PURCHASE_MANAGER"):
        perms = await db.bulk_upload_permissions.find_one({"tenant_id": user["tenant_id"]}) or {}
        if user.get("role") not in (perms.get("permissions", {}).get("vendors", []) or []):
            raise HTTPException(status_code=403, detail="Your role is not allowed to bulk-upload vendors.")
    rows = body.get("vendors") or []
    created, skipped, errors = 0, 0, []
    for i, r in enumerate(rows, start=1):
        if not r.get("name"): errors.append({"row": i, "error": "name required"}); continue
        existing = await db.org_vendors.find_one({"tenant_id": user["tenant_id"], "name": r.get("name")})
        if existing: skipped += 1; continue
        doc = {"id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], **r,
               "status": "ACTIVE", "created_at": now_iso(), "created_by": user["id"]}
        await db.org_vendors.insert_one(doc)
        created += 1
    return {"created": created, "skipped_existing": skipped, "errors": errors, "total": len(rows)}


# ---------- Team management for Vendor + Distributor (plan-aware) ----------
PORTAL_ROLE_SCOPE = {
    "VENDOR_ADMIN": {"VENDOR_ADMIN", "SALES_MANAGER", "SALES_EXECUTIVE", "PRODUCTION_MANAGER",
                     "QC_MANAGER", "DISPATCH_MANAGER", "WAREHOUSE_MANAGER", "FINANCE_MANAGER",
                     "ACCOUNTS_EXECUTIVE"},
    "VENDOR": {"VENDOR_ADMIN", "SALES_MANAGER", "SALES_EXECUTIVE", "PRODUCTION_MANAGER",
               "QC_MANAGER", "DISPATCH_MANAGER", "WAREHOUSE_MANAGER", "FINANCE_MANAGER",
               "ACCOUNTS_EXECUTIVE"},
    "DISTRIBUTOR": {"SALES_MANAGER", "SALES_EXECUTIVE", "SALES_COORDINATOR",
                    "WAREHOUSE_MANAGER", "DISPATCH_MANAGER", "FINANCE_MANAGER",
                    "ACCOUNTS_EXECUTIVE", "CA"},
    # ORG_ADMIN can invite any org sub-role (superset)
    "ORG_ADMIN": {"ORG_ADMIN", "SALES_MANAGER", "SALES_EXECUTIVE", "PROCUREMENT_MANAGER",
                  "PURCHASE_MANAGER", "PURCHASE_EXECUTIVE", "INVENTORY_MANAGER",
                  "STORE_MANAGER", "WAREHOUSE_MANAGER", "PRODUCTION_MANAGER", "QC_MANAGER",
                  "DISPATCH_MANAGER", "DISPATCH_EXECUTIVE", "SALES_MARKETING_MANAGER",
                  "FINANCE_MANAGER", "ACCOUNTS_EXECUTIVE", "HR_MANAGER", "CA"},
}


def _allowed_portal_roles(user_role: str) -> set:
    return PORTAL_ROLE_SCOPE.get(user_role, set())


@api.get("/portal/team")
async def portal_team(user: dict = Depends(require_approved)):
    """Return staff list + plan seat usage for Vendor Admin / Distributor tenants."""
    if user.get("role") not in ("VENDOR_ADMIN", "VENDOR", "DISTRIBUTOR", "ORG_ADMIN"):
        raise HTTPException(status_code=403, detail="Team management is only for portal admins")
    members = await db.users.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    tenant = await db.tenants.find_one({"id": user["tenant_id"]}) or {}
    plan_code = (tenant.get("subscription") or {}).get("plan_code")
    plan = await db.platform_plans.find_one({"code": plan_code}) if plan_code else None
    max_users = (plan or {}).get("max_users_default")
    included_roles = (plan or {}).get("included_roles") or []
    def _strip(m):
        d = sanitize_doc(m)
        d.pop("password_hash", None)
        d.pop("totp_secret", None)
        return d
    return {
        "members": [_strip(m) for m in members],
        "plan": {"code": plan_code, "max_users": max_users, "included_roles": included_roles},
    }


class TeamMemberCreate(BaseModel):
    email: str
    full_name: str
    role: str
    phone: Optional[str] = None
    price_access: bool = False


@api.post("/portal/team")
async def portal_team_create(body: TeamMemberCreate, request: Request, user: dict = Depends(require_approved)):
    if user.get("role") not in ("VENDOR_ADMIN", "VENDOR", "DISTRIBUTOR", "ORG_ADMIN"):
        raise HTTPException(status_code=403, detail="Only portal admins can add team members")
    allowed = _allowed_portal_roles(user["role"])
    if body.role not in allowed:
        raise HTTPException(status_code=403, detail=f"Role {body.role} is not permitted in this portal")
    if await db.users.find_one({"email": body.email}):
        raise HTTPException(status_code=409, detail="Email already exists")
    # Plan seat gate
    tenant = await db.tenants.find_one({"id": user["tenant_id"]}) or {}
    plan_code = (tenant.get("subscription") or {}).get("plan_code")
    plan = await db.platform_plans.find_one({"code": plan_code}) if plan_code else None
    if plan and plan.get("max_users_default"):
        cur = await db.users.count_documents({"tenant_id": user["tenant_id"]})
        if cur >= plan["max_users_default"]:
            raise HTTPException(status_code=402, detail=f"Plan seat limit ({plan['max_users_default']}) reached. Upgrade your plan.")
    doc = {
        "id": str(uuid.uuid4()), "email": body.email, "full_name": body.full_name,
        "phone": body.phone, "role": body.role, "tenant_id": user["tenant_id"],
        "account_status": "APPROVED", "price_access": body.price_access,
        "password_hash": hash_password("timesphere@2026"),
        "mfa_enabled": False, "created_at": now_iso(), "updated_at": now_iso(),
    }
    await db.users.insert_one(doc)
    await log_audit(user, "team.member.create", "user", doc["id"], new={"email": body.email, "role": body.role}, request=request)
    out = sanitize_doc(doc)
    out.pop("password_hash", None)
    return out


@api.patch("/portal/team/{uid}")
async def portal_team_update(uid: str, body: dict, request: Request, user: dict = Depends(require_approved)):
    if user.get("role") not in ("VENDOR_ADMIN", "VENDOR", "DISTRIBUTOR", "ORG_ADMIN"):
        raise HTTPException(status_code=403, detail="Only portal admins")
    target = await db.users.find_one({"id": uid, "tenant_id": user["tenant_id"]})
    if not target: raise HTTPException(status_code=404, detail="User not found")
    allowed_fields = {"full_name", "phone", "role", "price_access", "account_status"}
    updates = {k: v for k, v in body.items() if k in allowed_fields}
    if "role" in updates:
        allowed = _allowed_portal_roles(user["role"])
        if updates["role"] not in allowed:
            raise HTTPException(status_code=403, detail=f"Role {updates['role']} is not permitted in this portal")
    if updates:
        updates["updated_at"] = now_iso()
        await db.users.update_one({"id": uid}, {"$set": updates})
    await log_audit(user, "team.member.update", "user", uid, new=updates, request=request)
    fresh = await db.users.find_one({"id": uid})
    out = sanitize_doc(fresh)
    out.pop("password_hash", None)
    return out


@api.delete("/portal/team/{uid}")
async def portal_team_delete(uid: str, request: Request, user: dict = Depends(require_approved)):
    if user.get("role") not in ("VENDOR_ADMIN", "VENDOR", "DISTRIBUTOR", "ORG_ADMIN"):
        raise HTTPException(status_code=403, detail="Only portal admins")
    if uid == user["id"]:
        raise HTTPException(status_code=400, detail="You cannot delete yourself")
    target = await db.users.find_one({"id": uid, "tenant_id": user["tenant_id"]})
    if not target: raise HTTPException(status_code=404, detail="User not found")
    await db.users.delete_one({"id": uid})
    await log_audit(user, "team.member.delete", "user", uid, prev={"email": target.get("email"), "role": target.get("role")}, request=request)
    return {"ok": True}




# ---------- Quotations ----------
def _calc_total(lines):
    total = 0
    for line in lines:
        ld = line if isinstance(line, dict) else line.model_dump()
        net = ld["qty"] * ld["unit_price"] * (1 - (ld.get("discount_pct", 0) or 0) / 100)
        total += net
    return round(total, 2)


@api.get("/sales/quotations")
async def list_quotations(user: dict = Depends(require_approved), status: Optional[str] = None):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if status:
        q["status"] = status
    if user["role"] == "SALES_EXECUTIVE":
        q["created_by"] = user["id"]
    items = await db.quotations.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/quotations")
async def create_quotation(body: QuotationCreate, request: Request, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    cust = await db.customers.find_one({"id": body.customer_id, "tenant_id": user["tenant_id"]})
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    qno = f"Q-{datetime.now().strftime('%Y%m')}-{uuid.uuid4().hex[:4].upper()}"
    doc = {
        "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
        "number": qno, "customer_id": cust["id"], "customer_name": cust["name"],
        "lines": [line.model_dump() for line in body.lines],
        "total": _calc_total(body.lines),
        "valid_until": body.valid_until, "notes": body.notes,
        "status": "DRAFT", "created_by": user["id"], "created_at": now_iso(),
    }
    await db.quotations.insert_one(doc)
    await log_audit(user, "quotation.create", "quotation", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/sales/quotations/{qid}/transition")
async def quotation_transition(qid: str, status: str, request: Request, user: dict = Depends(require_approved)):
    """DRAFT → SENT → APPROVED/REJECTED/EXPIRED — Sales Mgr or Org Admin can approve."""
    if status not in ("SENT", "APPROVED", "REJECTED", "EXPIRED"):
        raise HTTPException(status_code=400, detail="Invalid status")
    prev = await db.quotations.find_one({"id": qid, "tenant_id": user["tenant_id"]})
    if not prev:
        raise HTTPException(status_code=404, detail="Quotation not found")
    if status in ("APPROVED", "REJECTED") and not _is_sales_manager_or_admin(user):
        raise HTTPException(status_code=403, detail="Only Sales Manager or Org Admin can approve/reject")
    await db.quotations.update_one({"id": qid}, {"$set": {"status": status, f"{status.lower()}_at": now_iso(), f"{status.lower()}_by": user["email"]}})
    await log_audit(user, f"quotation.{status.lower()}", "quotation", qid, request=request)
    if status == "APPROVED" and prev.get("created_by") != user["id"]:
        await notify(prev["created_by"], title="Quotation approved",
                      body=f"{prev['number']} for {prev['customer_name']} is approved.",
                      link="/sales/quotations", kind="success", tenant_id=user["tenant_id"])
    return {"ok": True, "status": status}


@api.post("/sales/quotations/{qid}/duplicate")
async def duplicate_quotation(qid: str, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    src = await db.quotations.find_one({"id": qid, "tenant_id": user["tenant_id"]})
    if not src:
        raise HTTPException(status_code=404, detail="Quotation not found")
    qno = f"Q-{datetime.now().strftime('%Y%m')}-{uuid.uuid4().hex[:4].upper()}"
    doc = {**sanitize_doc(src), "id": str(uuid.uuid4()), "number": qno, "status": "DRAFT",
            "created_at": now_iso(), "created_by": user["id"]}
    for k in ("sent_at","approved_at","rejected_at","expired_at"):
        doc.pop(k, None)
    await db.quotations.insert_one(doc)
    return sanitize_doc(doc)


@api.post("/sales/quotations/{qid}/convert-to-order")
async def convert_quote_to_order(qid: str, request: Request, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = await db.quotations.find_one({"id": qid, "tenant_id": user["tenant_id"]})
    if not q:
        raise HTTPException(status_code=404, detail="Quotation not found")
    if q["status"] != "APPROVED":
        raise HTTPException(status_code=400, detail="Only approved quotations can be converted")
    ono = f"SO-{datetime.now().strftime('%Y%m')}-{uuid.uuid4().hex[:4].upper()}"
    order = {
        "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "number": ono,
        "customer_id": q["customer_id"], "customer_name": q["customer_name"],
        "quotation_id": q["id"], "quotation_number": q["number"],
        "lines": q["lines"], "total": q["total"],
        "status": "PENDING", "created_by": user["id"], "created_at": now_iso(),
    }
    await db.sales_orders.insert_one(order)
    await log_audit(user, "sales_order.create", "sales_order", order["id"], new=order, request=request)
    return sanitize_doc(order)


# ---------- Sales Orders ----------
@api.get("/sales/orders")
async def list_sales_orders(user: dict = Depends(require_approved), status: Optional[str] = None):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if status:
        q["status"] = status
    if user["role"] == "SALES_EXECUTIVE":
        q["created_by"] = user["id"]
    items = await db.sales_orders.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/orders")
async def create_sales_order(body: SalesOrderCreate, request: Request, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    cust = await db.customers.find_one({"id": body.customer_id, "tenant_id": user["tenant_id"]})
    if not cust:
        raise HTTPException(status_code=404, detail="Customer not found")
    ono = f"SO-{datetime.now().strftime('%Y%m')}-{uuid.uuid4().hex[:4].upper()}"
    doc = {
        "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "number": ono,
        "customer_id": cust["id"], "customer_name": cust["name"],
        "lines": [line.model_dump() for line in body.lines],
        "total": _calc_total(body.lines),
        "warehouse_id": body.warehouse_id, "notes": body.notes,
        "status": "PENDING", "created_by": user["id"], "created_at": now_iso(),
    }
    await db.sales_orders.insert_one(doc)
    await log_audit(user, "sales_order.create", "sales_order", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/sales/orders/{oid}/transition")
async def order_transition(oid: str, status: str, request: Request, user: dict = Depends(require_approved)):
    if status not in ("CONFIRMED", "PROCESSING", "DISPATCHED", "DELIVERED", "CANCELLED"):
        raise HTTPException(status_code=400, detail="Invalid status")
    prev = await db.sales_orders.find_one({"id": oid, "tenant_id": user["tenant_id"]})
    if not prev:
        raise HTTPException(status_code=404, detail="Order not found")
    await db.sales_orders.update_one({"id": oid}, {"$set": {"status": status, f"{status.lower()}_at": now_iso()}})
    await log_audit(user, f"sales_order.{status.lower()}", "sales_order", oid, request=request)
    return {"ok": True, "status": status}


# ---------- Visits ----------
@api.get("/sales/visits")
async def list_visits(user: dict = Depends(require_approved), status: Optional[str] = None):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if status:
        q["status"] = status
    if user["role"] == "SALES_EXECUTIVE":
        q["executive_id"] = user["id"]
    items = await db.sales_visits.find(q).sort("scheduled_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/visits")
async def create_visit(body: VisitCreate, user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "executive_id": user["id"], "executive_email": user["email"],
            "status": "PLANNED", "created_at": now_iso()}
    await db.sales_visits.insert_one(doc)
    return sanitize_doc(doc)


@api.post("/sales/visits/{vid}/checkin")
async def visit_checkin(vid: str, body: VisitCheckin, user: dict = Depends(require_approved)):
    await db.sales_visits.update_one({"id": vid, "tenant_id": user["tenant_id"]},
        {"$set": {"status": "IN_PROGRESS", "checkin": {**body.model_dump(), "at": now_iso()}}})
    return {"ok": True}


@api.post("/sales/visits/{vid}/checkout")
async def visit_checkout(vid: str, body: VisitCheckin, user: dict = Depends(require_approved)):
    await db.sales_visits.update_one({"id": vid, "tenant_id": user["tenant_id"]},
        {"$set": {"status": "COMPLETED", "checkout": {**body.model_dump(), "at": now_iso()}}})
    return {"ok": True}


# ---------- Targets ----------
@api.get("/sales/targets")
async def list_targets(user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if user["role"] == "SALES_EXECUTIVE":
        q["user_id"] = user["id"]
    items = await db.sales_targets.find(q).sort("period", -1).to_list(200)
    # decorate with achievement
    out = []
    for t in items:
        td = sanitize_doc(t)
        # period in YYYY-MM
        try:
            year, month = td["period"].split("-")
            start = f"{year}-{month}-01"
            from calendar import monthrange
            last_day = monthrange(int(year), int(month))[1]
            end = f"{year}-{month}-{last_day:02d}"
            achieved = 0
            async for o in db.sales_orders.find({
                "tenant_id": user["tenant_id"], "created_by": td["user_id"],
                "created_at": {"$gte": start, "$lte": end + "T23:59:59"},
                "status": {"$in": ["CONFIRMED","PROCESSING","DISPATCHED","DELIVERED"]},
            }):
                achieved += o.get("total", 0)
            td["achieved"] = round(achieved, 2)
            td["achievement_pct"] = round(100 * achieved / td["target_value"], 1) if td["target_value"] else 0
        except Exception:
            td["achieved"] = 0
            td["achievement_pct"] = 0
        out.append(td)
    return out


@api.post("/sales/targets")
async def set_target(body: TargetCreate, user: dict = Depends(require_approved)):
    if not _is_sales_manager_or_admin(user):
        raise HTTPException(status_code=403, detail="Only Sales Manager / Org Admin can set targets")
    existing = await db.sales_targets.find_one({"tenant_id": user["tenant_id"], "user_id": body.user_id, "period": body.period})
    if existing:
        await db.sales_targets.update_one({"id": existing["id"]}, {"$set": {**body.model_dump(), "updated_at": now_iso()}})
        return sanitize_doc(await db.sales_targets.find_one({"id": existing["id"]}))
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "created_at": now_iso()}
    await db.sales_targets.insert_one(doc)
    return sanitize_doc(doc)


# ---------- Collections (payment follow-up) ----------
@api.get("/sales/collections")
async def list_collections(user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    # Pull AR invoices where balance > 0 from finance.invoices
    rows = []
    async for inv in db.invoices.find({"tenant_id": user["tenant_id"], "type": {"$in": ["CUSTOMER", "SALES"]}, "status": {"$ne": "PAID"}}):
        rows.append(sanitize_doc(inv))
    return rows


@api.post("/sales/collections/{invoice_id}/remind")
async def send_payment_reminder(invoice_id: str, user: dict = Depends(require_approved)):
    inv = await db.invoices.find_one({"id": invoice_id, "tenant_id": user["tenant_id"]})
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found")
    # In-app notification proxy (real email/whatsapp wired via Integrations later)
    customer = await db.customers.find_one({"id": inv.get("customer_id")})
    msg = f"Reminder sent for invoice {inv.get('number')} (₹{inv.get('total',0):,})"
    await db.collection_reminders.insert_one({"id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
        "invoice_id": invoice_id, "sent_by": user["email"], "sent_to": (customer or {}).get("email"),
        "channel": "INAPP_MOCK", "sent_at": now_iso(), "message": msg})
    return {"ok": True, "message": msg}


# ---------- Team Management ----------
@api.get("/sales/team")
async def list_sales_team(user: dict = Depends(require_approved)):
    if not _is_sales_manager_or_admin(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.users.find({"tenant_id": user["tenant_id"],
                                  "role": {"$in": ["SALES_EXECUTIVE", "SALES_COORDINATOR"]}}).to_list(200)
    out = []
    for u in items:
        # Aggregate basic perf for current month
        from calendar import monthrange
        now = datetime.now(timezone.utc)
        start = f"{now.year}-{now.month:02d}-01"
        end = f"{now.year}-{now.month:02d}-{monthrange(now.year, now.month)[1]:02d}T23:59:59"
        orders = await db.sales_orders.count_documents({"tenant_id": user["tenant_id"], "created_by": u["id"], "created_at": {"$gte": start, "$lte": end}})
        revenue = 0
        async for o in db.sales_orders.find({"tenant_id": user["tenant_id"], "created_by": u["id"], "created_at": {"$gte": start, "$lte": end}}):
            revenue += o.get("total", 0)
        leads_assigned = await db.leads.count_documents({"tenant_id": user["tenant_id"], "assigned_to": u["id"]})
        visits = await db.sales_visits.count_documents({"tenant_id": user["tenant_id"], "executive_id": u["id"], "status": "COMPLETED"})
        out.append({"id": u["id"], "full_name": u.get("full_name"), "email": u["email"], "role": u["role"],
                     "month_revenue": round(revenue, 2), "month_orders": orders, "leads_assigned": leads_assigned, "completed_visits": visits})
    return out


# ---------- Dashboard KPIs ----------
@api.get("/sales/kpis")
async def sales_kpis(user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    tid = user["tenant_id"]
    today_iso = datetime.now(timezone.utc).date().isoformat()
    month_start = today_iso[:7] + "-01"

    # Restrict to executive's own data if SALES_EXECUTIVE
    scope_q = {"tenant_id": tid}
    if user["role"] == "SALES_EXECUTIVE":
        scope_q["created_by"] = user["id"]

    sales_today = 0
    async for o in db.sales_orders.find({**scope_q, "created_at": {"$gte": today_iso}, "status": {"$ne": "CANCELLED"}}):
        sales_today += o.get("total", 0)
    sales_month = 0
    async for o in db.sales_orders.find({**scope_q, "created_at": {"$gte": month_start}, "status": {"$ne": "CANCELLED"}}):
        sales_month += o.get("total", 0)

    leads_q = {"tenant_id": tid}
    if user["role"] == "SALES_EXECUTIVE":
        leads_q["assigned_to"] = user["id"]
    new_leads_today = await db.leads.count_documents({**leads_q, "created_at": {"$gte": today_iso}})
    leads_assigned = await db.leads.count_documents({**leads_q, "stage": {"$nin": ["WON", "LOST", "ARCHIVED"]}})
    followups_due = await db.leads.count_documents({**leads_q, "next_followup_at": {"$lte": today_iso + "T23:59:59"}, "stage": {"$nin": ["WON", "LOST", "ARCHIVED"]}})

    pend_quotes = await db.quotations.count_documents({**scope_q, "status": "DRAFT"})
    awaiting_quotes = await db.quotations.count_documents({**scope_q, "status": "SENT"})

    confirmed = await db.sales_orders.count_documents({**scope_q, "status": "CONFIRMED"})
    pending_orders = await db.sales_orders.count_documents({**scope_q, "status": "PENDING"})

    # Target achievement (Sales Mgr: tenant; Exec: own)
    tgt_q = {"tenant_id": tid, "period": today_iso[:7]}
    if user["role"] == "SALES_EXECUTIVE":
        tgt_q["user_id"] = user["id"]
    target_doc = await db.sales_targets.find_one(tgt_q)
    target_val = (target_doc or {}).get("target_value", 0)
    target_pct = round(100 * sales_month / target_val, 1) if target_val else 0

    collection_pending = 0
    async for inv in db.invoices.find({"tenant_id": tid, "type": {"$in": ["CUSTOMER","SALES"]}, "status": {"$ne": "PAID"}}):
        collection_pending += inv.get("balance", inv.get("total", 0))

    dealer_orders = await db.sales_orders.count_documents({**scope_q, "created_at": {"$gte": month_start}})
    customer_visits = await db.sales_visits.count_documents({"tenant_id": tid, "executive_id": user["id"], "status": "COMPLETED", "created_at": {"$gte": month_start}}) if user["role"] == "SALES_EXECUTIVE" else await db.sales_visits.count_documents({"tenant_id": tid, "status": "COMPLETED", "created_at": {"$gte": month_start}})

    return {
        "sales_today": round(sales_today, 2), "sales_month": round(sales_month, 2),
        "pending_quotations": pend_quotes, "awaiting_approval": awaiting_quotes,
        "confirmed_orders": confirmed, "pending_orders": pending_orders,
        "leads_assigned": leads_assigned, "new_leads_today": new_leads_today,
        "followups_due_today": followups_due, "collection_pending": round(collection_pending, 2),
        "dealer_orders": dealer_orders, "customer_visits": customer_visits,
        "target_achievement_pct": target_pct, "target_value": target_val,
    }


# ===========================================================================
# End Sales Manager
# ===========================================================================


# ===========================================================================
# Sales Executive — Expenses, Leave, Daily Tasks
# ===========================================================================
class ExpenseCreate(BaseModel):
    kind: Literal["TRAVEL", "FUEL", "ALLOWANCE", "OTHER"] = "TRAVEL"
    amount: float
    incurred_on: str   # YYYY-MM-DD
    description: Optional[str] = None
    bill_url: Optional[str] = None


class LeaveRequestCreate(BaseModel):
    kind: Literal["CASUAL", "SICK", "PRIVILEGED", "UNPAID"] = "CASUAL"
    from_date: str
    to_date: str
    reason: Optional[str] = None


class TaskCreate(BaseModel):
    title: str
    due_at: Optional[str] = None
    priority: Literal["LOW", "MEDIUM", "HIGH"] = "MEDIUM"
    notes: Optional[str] = None
    customer_id: Optional[str] = None
    lead_id: Optional[str] = None


@api.get("/sales/expenses")
async def list_expenses(user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if user["role"] == "SALES_EXECUTIVE":
        q["user_id"] = user["id"]
    items = await db.expense_claims.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/expenses")
async def submit_expense(body: ExpenseCreate, user: dict = Depends(require_approved)):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "user_id": user["id"], "user_email": user["email"],
            "status": "SUBMITTED", "created_at": now_iso()}
    await db.expense_claims.insert_one(doc)
    return sanitize_doc(doc)


@api.post("/sales/expenses/{eid}/decide")
async def decide_expense(eid: str, body: ApprovalAction, user: dict = Depends(require_approved)):
    if not _is_sales_manager_or_admin(user):
        raise HTTPException(status_code=403, detail="Only Sales Manager / Org Admin can act")
    status = "APPROVED" if body.action == "APPROVE" else "REJECTED"
    await db.expense_claims.update_one({"id": eid, "tenant_id": user["tenant_id"]},
        {"$set": {"status": status, "decided_by": user["email"], "decided_at": now_iso(), "decision_note": body.note}})
    return {"ok": True, "status": status}


@api.get("/sales/leaves")
async def list_leaves(user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"]}
    if user["role"] == "SALES_EXECUTIVE":
        q["user_id"] = user["id"]
    items = await db.leave_requests.find(q).sort("created_at", -1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/leaves")
async def apply_leave(body: LeaveRequestCreate, user: dict = Depends(require_approved)):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "user_id": user["id"], "user_email": user["email"],
            "status": "PENDING", "created_at": now_iso()}
    await db.leave_requests.insert_one(doc)
    return sanitize_doc(doc)


@api.post("/sales/leaves/{lid}/decide")
async def decide_leave(lid: str, body: ApprovalAction, user: dict = Depends(require_approved)):
    if not _is_sales_manager_or_admin(user):
        raise HTTPException(status_code=403, detail="Only Sales Manager / Org Admin can act")
    status = "APPROVED" if body.action == "APPROVE" else "REJECTED"
    await db.leave_requests.update_one({"id": lid, "tenant_id": user["tenant_id"]},
        {"$set": {"status": status, "decided_by": user["email"], "decided_at": now_iso(), "decision_note": body.note}})
    return {"ok": True, "status": status}


@api.get("/sales/tasks")
async def list_tasks(user: dict = Depends(require_approved)):
    if not _sales_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    q = {"tenant_id": user["tenant_id"], "user_id": user["id"]}
    items = await db.sales_tasks.find(q).sort("due_at", 1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/sales/tasks")
async def create_task(body: TaskCreate, user: dict = Depends(require_approved)):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "user_id": user["id"], "done": False, "created_at": now_iso()}
    await db.sales_tasks.insert_one(doc)
    return sanitize_doc(doc)


@api.post("/sales/tasks/{tid}/done")
async def mark_task_done(tid: str, user: dict = Depends(require_approved)):
    await db.sales_tasks.update_one({"id": tid, "user_id": user["id"]}, {"$set": {"done": True, "done_at": now_iso()}})
    return {"ok": True}


# ===========================================================================
# End Sales Executive
# ===========================================================================


# ===========================================================================
# Dealer Portal — Catalog, Cart, Wishlist, Quotations, Orders, Payments,
# Loyalty, Returns, Reports. Real Stripe payments. No mocks.
# ===========================================================================
from emergentintegrations.payments.stripe.checkout import (  # noqa: E402
    StripeCheckout, CheckoutSessionRequest,
)

STRIPE_API_KEY = os.environ.get("STRIPE_API_KEY")


def _is_dealer(user: dict) -> bool:
    return user.get("role") == "DEALER"


# ---------- Models ----------
class CartLine(BaseModel):
    product_id: str
    qty: int = 1


class CartUpsert(BaseModel):
    product_id: str
    qty: int = 1


class WishlistAdd(BaseModel):
    product_id: str


class DealerOrderCreate(BaseModel):
    delivery_address: str
    notes: Optional[str] = None
    use_loyalty_points: int = 0   # how many points to redeem; 1pt = ₹1
    redeem_credit_note: Optional[str] = None


class DealerQuoteRequest(BaseModel):
    lines: List[CartLine]
    remarks: Optional[str] = None


class ReturnCreate(BaseModel):
    order_id: str
    line_indexes: List[int] = []
    reason: str
    photo_urls: List[str] = []


class CheckoutInit(BaseModel):
    order_id: str
    origin_url: str


# ---------- Helpers ----------
async def _dealer_record(user: dict) -> Optional[dict]:
    if not user.get("dealer_id"):
        return None
    return await db.sales_dealers.find_one({"id": user["dealer_id"]})


async def _cart_doc(user: dict) -> dict:
    cart = await db.dealer_carts.find_one({"user_id": user["id"]})
    if not cart:
        cart = {"id": str(uuid.uuid4()), "user_id": user["id"], "lines": [], "created_at": now_iso()}
        await db.dealer_carts.insert_one(cart)
    return cart


async def _ensure_loyalty(user: dict) -> dict:
    acc = await db.loyalty_accounts.find_one({"user_id": user["id"]})
    if not acc:
        acc = {"id": str(uuid.uuid4()), "user_id": user["id"], "dealer_id": user.get("dealer_id"),
                "balance": 0, "lifetime_earned": 0, "lifetime_redeemed": 0, "created_at": now_iso()}
        await db.loyalty_accounts.insert_one(acc)
    return acc


async def _add_loyalty(user: dict, points: int, kind: str, ref: str):
    acc = await _ensure_loyalty(user)
    new_bal = acc["balance"] + points
    update = {"balance": new_bal, "updated_at": now_iso()}
    if points > 0:
        update["lifetime_earned"] = acc.get("lifetime_earned", 0) + points
    else:
        update["lifetime_redeemed"] = acc.get("lifetime_redeemed", 0) + abs(points)
    await db.loyalty_accounts.update_one({"id": acc["id"]}, {"$set": update})
    await db.loyalty_ledger.insert_one({"id": str(uuid.uuid4()), "user_id": user["id"],
        "delta": points, "balance_after": new_bal, "kind": kind, "ref": ref, "at": now_iso()})


# ---------- Catalogue (re-uses /catalog, but adds dealer pricing) ----------
@api.get("/dealer/catalog")
async def dealer_catalog(user: dict = Depends(require_approved),
                           category: Optional[str] = None, finish: Optional[str] = None,
                           color: Optional[str] = None, search: Optional[str] = None):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    q = {"moderation_status": {"$in": ["APPROVED", None]}}
    if category:
        q["category"] = category
    if finish:
        q["finish"] = finish
    if color:
        q["color"] = color
    if search:
        q["name"] = {"$regex": search, "$options": "i"}
    items = await db.catalog.find(q).sort("created_at", -1).to_list(500)
    # apply dealer pricing tier
    dealer = await _dealer_record(user)
    tier = (dealer or {}).get("pricing_tier", "STANDARD")
    discount = {"STANDARD": 0, "SILVER": 5, "GOLD": 10, "PLATINUM": 15}.get(tier, 0)
    out = []
    for p in items:
        d = sanitize_doc(p)
        mrp = float(d.get("price_per_box") or d.get("price") or 0)
        d["mrp"] = mrp
        d["dealer_price"] = round(mrp * (1 - discount / 100), 2)
        d["title"] = d.get("name") or d.get("title") or "Tile"
        d["image_url"] = d.get("image_url") or d.get("image") or None
        d["unit"] = "box"
        out.append(d)
    return out


@api.get("/dealer/catalog/{pid}")
async def dealer_product(pid: str, user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    p = await db.catalog.find_one({"id": pid})
    if not p:
        raise HTTPException(status_code=404, detail="Product not found")
    d = sanitize_doc(p)
    dealer = await _dealer_record(user)
    discount = {"STANDARD": 0, "SILVER": 5, "GOLD": 10, "PLATINUM": 15}.get((dealer or {}).get("pricing_tier", "STANDARD"), 0)
    mrp = float(d.get("price_per_box") or d.get("price") or 0)
    d["mrp"] = mrp
    d["dealer_price"] = round(mrp * (1 - discount / 100), 2)
    d["title"] = d.get("name") or d.get("title") or "Tile"
    d["image_url"] = d.get("image_url") or d.get("image") or None
    return d


# ---------- Cart ----------
@api.get("/dealer/cart")
async def get_cart(user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    cart = await _cart_doc(user)
    enriched = []
    total = 0
    for line in cart.get("lines", []):
        p = await db.catalog.find_one({"id": line["product_id"]})
        if not p:
            continue
        dp = await dealer_product(p["id"], user)
        sub = dp["dealer_price"] * line["qty"]
        enriched.append({**line, "title": p.get("name") or p.get("title") or "Tile",
                          "image": p.get("image_url"), "unit_price": dp["dealer_price"], "subtotal": sub})
        total += sub
    return {"id": cart["id"], "lines": enriched, "total": round(total, 2)}


@api.post("/dealer/cart")
async def upsert_cart(body: CartUpsert, user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    cart = await _cart_doc(user)
    lines = cart.get("lines", [])
    found = False
    for line in lines:
        if line["product_id"] == body.product_id:
            line["qty"] = body.qty
            found = True
    if not found:
        lines.append({"product_id": body.product_id, "qty": body.qty})
    lines = [line for line in lines if line["qty"] > 0]
    await db.dealer_carts.update_one({"id": cart["id"]}, {"$set": {"lines": lines, "updated_at": now_iso()}})
    return await get_cart(user)


@api.delete("/dealer/cart/{product_id}")
async def remove_cart(product_id: str, user: dict = Depends(require_approved)):
    cart = await _cart_doc(user)
    lines = [line for line in cart.get("lines", []) if line["product_id"] != product_id]
    await db.dealer_carts.update_one({"id": cart["id"]}, {"$set": {"lines": lines, "updated_at": now_iso()}})
    return await get_cart(user)


# ---------- Wishlist ----------
@api.get("/dealer/wishlist")
async def get_wishlist(user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    rows = await db.dealer_wishlists.find({"user_id": user["id"]}).to_list(200)
    out = []
    for r in rows:
        p = await db.catalog.find_one({"id": r["product_id"]})
        if p:
            out.append({**sanitize_doc(r), "title": p.get("name") or p.get("title") or "Tile",
                          "image": p.get("image_url"), "price": float(p.get("price_per_box") or p.get("price") or 0)})
    return out


@api.post("/dealer/wishlist")
async def add_wishlist(body: WishlistAdd, user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    if await db.dealer_wishlists.find_one({"user_id": user["id"], "product_id": body.product_id}):
        return {"ok": True, "duplicate": True}
    await db.dealer_wishlists.insert_one({"id": str(uuid.uuid4()), "user_id": user["id"],
        "product_id": body.product_id, "added_at": now_iso()})
    return {"ok": True}


@api.delete("/dealer/wishlist/{product_id}")
async def remove_wishlist(product_id: str, user: dict = Depends(require_approved)):
    await db.dealer_wishlists.delete_one({"user_id": user["id"], "product_id": product_id})
    return {"ok": True}


# ---------- Quotation Requests ----------
@api.get("/dealer/quote-requests")
async def list_quote_requests(user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    items = await db.dealer_quote_requests.find({"user_id": user["id"]}).sort("created_at", -1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/dealer/quote-requests")
async def request_quote(body: DealerQuoteRequest, user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    enriched = []
    for line in body.lines:
        p = await db.catalog.find_one({"id": line.product_id})
        if p:
            enriched.append({"product_id": line.product_id,
                              "title": p.get("name") or p.get("title") or "Tile",
                              "qty": line.qty,
                              "list_price": float(p.get("price_per_box") or p.get("price") or 0)})
    doc = {"id": str(uuid.uuid4()), "user_id": user["id"], "dealer_id": user.get("dealer_id"),
            "lines": enriched, "remarks": body.remarks, "status": "PENDING", "created_at": now_iso()}
    await db.dealer_quote_requests.insert_one(doc)
    return sanitize_doc(doc)


# ---------- Dealer Orders ----------
@api.get("/dealer/orders")
async def list_dealer_orders(user: dict = Depends(require_approved), status: Optional[str] = None):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    q = {"user_id": user["id"]}
    if status:
        q["status"] = status
    items = await db.dealer_orders.find(q).sort("created_at", -1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.get("/dealer/orders/{oid}")
async def get_dealer_order(oid: str, user: dict = Depends(require_approved)):
    o = await db.dealer_orders.find_one({"id": oid, "user_id": user["id"]})
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    return sanitize_doc(o)


@api.post("/dealer/orders")
async def place_dealer_order(body: DealerOrderCreate, user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    cart = await get_cart(user)
    if not cart["lines"]:
        raise HTTPException(status_code=400, detail="Cart is empty")
    subtotal = cart["total"]
    # Loyalty redemption (1 point = ₹1, capped at 20% of order)
    loyalty = await _ensure_loyalty(user)
    redeem = min(body.use_loyalty_points or 0, int(subtotal * 0.20), loyalty["balance"])
    total = round(subtotal - redeem, 2)
    earn_points = int(total * 0.02)  # 2% cashback in points

    ono = f"DO-{datetime.now().strftime('%Y%m')}-{uuid.uuid4().hex[:5].upper()}"
    doc = {
        "id": str(uuid.uuid4()), "number": ono, "user_id": user["id"], "dealer_id": user.get("dealer_id"),
        "lines": cart["lines"], "subtotal": subtotal, "loyalty_redeemed": redeem, "total": total,
        "delivery_address": body.delivery_address, "notes": body.notes,
        "status": "PENDING_PAYMENT", "payment_status": "UNPAID", "earn_points": earn_points,
        "tracking": [{"at": now_iso(), "status": "PENDING_PAYMENT", "by": user["email"]}],
        "created_at": now_iso(),
    }
    await db.dealer_orders.insert_one(doc)
    if redeem > 0:
        await _add_loyalty(user, -redeem, "REDEEM", doc["id"])
    # Empty cart
    await db.dealer_carts.update_one({"user_id": user["id"]}, {"$set": {"lines": []}})
    return sanitize_doc(doc)


@api.post("/dealer/orders/{oid}/cancel")
async def cancel_dealer_order(oid: str, user: dict = Depends(require_approved)):
    o = await db.dealer_orders.find_one({"id": oid, "user_id": user["id"]})
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    if o["status"] not in ("PENDING_PAYMENT", "PAID"):
        raise HTTPException(status_code=400, detail="Order can no longer be cancelled")
    await db.dealer_orders.update_one({"id": oid},
        {"$set": {"status": "CANCELLED", "cancelled_at": now_iso()}, "$push": {"tracking": {"at": now_iso(), "status": "CANCELLED", "by": user["email"]}}})
    # Refund loyalty if any redeemed
    if o.get("loyalty_redeemed"):
        await _add_loyalty(user, o["loyalty_redeemed"], "REFUND_REDEEM", o["id"])
    return {"ok": True}


@api.post("/dealer/orders/{oid}/repeat")
async def repeat_order(oid: str, user: dict = Depends(require_approved)):
    o = await db.dealer_orders.find_one({"id": oid, "user_id": user["id"]})
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    cart = await _cart_doc(user)
    new_lines = [{"product_id": line["product_id"], "qty": line["qty"]} for line in o.get("lines", [])]
    await db.dealer_carts.update_one({"id": cart["id"]}, {"$set": {"lines": new_lines, "updated_at": now_iso()}})
    return {"ok": True, "lines": len(new_lines)}


# ---------- Stripe Checkout ----------
@api.post("/dealer/checkout/session")
async def create_checkout_session(body: CheckoutInit, http_request: Request, user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    if not STRIPE_API_KEY:
        raise HTTPException(status_code=500, detail="Stripe is not configured")
    order = await db.dealer_orders.find_one({"id": body.order_id, "user_id": user["id"]})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order["status"] not in ("PENDING_PAYMENT",):
        raise HTTPException(status_code=400, detail=f"Order is {order['status']} — cannot pay again")
    host_url = str(http_request.base_url).rstrip("/")
    webhook_url = f"{host_url}/api/webhook/stripe"
    stripe_checkout = StripeCheckout(api_key=STRIPE_API_KEY, webhook_url=webhook_url)

    origin = body.origin_url.rstrip("/")
    success_url = f"{origin}/dealer/orders/{order['id']}?session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{origin}/dealer/orders/{order['id']}"

    amount = float(order["total"])  # already includes loyalty deduction
    req = CheckoutSessionRequest(
        amount=amount, currency="inr",
        success_url=success_url, cancel_url=cancel_url,
        metadata={"order_id": order["id"], "user_id": user["id"], "order_number": order["number"]},
    )
    session = await stripe_checkout.create_checkout_session(req)
    # Pending payment_transactions row (mandatory per playbook)
    await db.payment_transactions.insert_one({
        "id": str(uuid.uuid4()), "session_id": session.session_id, "order_id": order["id"],
        "user_id": user["id"], "user_email": user["email"], "amount": amount, "currency": "inr",
        "payment_status": "initiated", "status": "open",
        "metadata": {"order_number": order["number"]}, "created_at": now_iso(),
    })
    return {"url": session.url, "session_id": session.session_id}


@api.get("/dealer/checkout/status/{session_id}")
async def checkout_status(session_id: str, user: dict = Depends(require_approved)):
    tx = await db.payment_transactions.find_one({"session_id": session_id, "user_id": user["id"]})
    if not tx:
        raise HTTPException(status_code=404, detail="Payment session not found")
    if tx["payment_status"] == "paid":
        return {"payment_status": "paid", "status": "complete", "order_id": tx["order_id"]}
    stripe_checkout = StripeCheckout(api_key=STRIPE_API_KEY, webhook_url="")
    st = await stripe_checkout.get_checkout_status(session_id)
    await db.payment_transactions.update_one({"session_id": session_id}, {"$set": {
        "payment_status": st.payment_status, "status": st.status, "amount_total": st.amount_total,
        "checked_at": now_iso()}})
    if st.payment_status == "paid" and tx["payment_status"] != "paid":
        # Mark order paid + grant loyalty (idempotent guard by payment_status check above)
        order = await db.dealer_orders.find_one({"id": tx["order_id"]})
        if order and order.get("payment_status") != "PAID":
            await db.dealer_orders.update_one({"id": order["id"]}, {"$set": {
                "payment_status": "PAID", "status": "CONFIRMED", "paid_at": now_iso()},
                "$push": {"tracking": {"at": now_iso(), "status": "PAID & CONFIRMED", "by": "stripe"}}})
            if order.get("earn_points"):
                fake_user = {"id": order["user_id"], "dealer_id": order.get("dealer_id"), "email": tx["user_email"]}
                await _add_loyalty(fake_user, order["earn_points"], "EARN", order["id"])
            await notify(order["user_id"], title="Payment received",
                          body=f"Order {order['number']} confirmed. {order.get('earn_points', 0)} loyalty points credited.",
                          link=f"/dealer/orders/{order['id']}", kind="success")
    return {"payment_status": st.payment_status, "status": st.status, "order_id": tx["order_id"]}


@api.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    body_bytes = await request.body()
    sig = request.headers.get("Stripe-Signature", "")
    stripe_checkout = StripeCheckout(api_key=STRIPE_API_KEY, webhook_url="")
    try:
        evt = await stripe_checkout.handle_webhook(body_bytes, sig)
    except Exception as e:
        logger.error(f"Stripe webhook error: {e}")
        return {"received": False}
    tx = await db.payment_transactions.find_one({"session_id": evt.session_id})
    if tx and evt.payment_status == "paid" and tx.get("payment_status") != "paid":
        await db.payment_transactions.update_one({"session_id": evt.session_id}, {"$set": {"payment_status": "paid"}})
        order = await db.dealer_orders.find_one({"id": tx["order_id"]})
        if order and order.get("payment_status") != "PAID":
            await db.dealer_orders.update_one({"id": order["id"]}, {"$set": {
                "payment_status": "PAID", "status": "CONFIRMED", "paid_at": now_iso()},
                "$push": {"tracking": {"at": now_iso(), "status": "PAID & CONFIRMED", "by": "stripe-webhook"}}})
    return {"received": True}


# ---------- Loyalty ----------
@api.get("/dealer/loyalty")
async def loyalty_summary(user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    acc = await _ensure_loyalty(user)
    ledger = await db.loyalty_ledger.find({"user_id": user["id"]}).sort("at", -1).to_list(50)
    return {"account": sanitize_doc(acc), "ledger": [sanitize_doc(line) for line in ledger]}


# ---------- Returns ----------
@api.get("/dealer/returns")
async def list_returns(user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    rows = await db.dealer_returns.find({"user_id": user["id"]}).sort("created_at", -1).to_list(100)
    return [sanitize_doc(i) for i in rows]


@api.post("/dealer/returns")
async def create_return(body: ReturnCreate, user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    order = await db.dealer_orders.find_one({"id": body.order_id, "user_id": user["id"]})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "user_id": user["id"],
            "status": "OPEN", "created_at": now_iso(), "order_number": order["number"]}
    await db.dealer_returns.insert_one(doc)
    return sanitize_doc(doc)


# ---------- Dashboard KPIs ----------
@api.get("/dealer/kpis")
async def dealer_kpis(user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    total = await db.dealer_orders.count_documents({"user_id": user["id"]})
    pending = await db.dealer_orders.count_documents({"user_id": user["id"], "status": {"$in": ["PENDING_PAYMENT", "CONFIRMED", "PROCESSING"]}})
    in_transit = await db.dealer_orders.count_documents({"user_id": user["id"], "status": "DISPATCHED"})
    delivered = await db.dealer_orders.count_documents({"user_id": user["id"], "status": "DELIVERED"})
    outstanding = 0
    async for o in db.dealer_orders.find({"user_id": user["id"], "payment_status": {"$ne": "PAID"}, "status": {"$ne": "CANCELLED"}}):
        outstanding += o.get("total", 0)
    dealer = await _dealer_record(user)
    acc = await _ensure_loyalty(user)
    cart = await db.dealer_carts.find_one({"user_id": user["id"]}) or {"lines": []}
    return {
        "total_orders": total, "pending_orders": pending, "in_transit": in_transit, "delivered": delivered,
        "outstanding_balance": round(outstanding, 2),
        "available_credit": max((dealer or {}).get("credit_limit", 0) - outstanding, 0),
        "credit_limit": (dealer or {}).get("credit_limit", 0),
        "loyalty_points": acc["balance"], "cart_items": sum(line["qty"] for line in cart.get("lines", [])),
    }


# ---------- Profile ----------
@api.get("/dealer/profile")
async def dealer_profile(user: dict = Depends(require_approved)):
    if not _is_dealer(user):
        raise HTTPException(status_code=403, detail="Dealer access only")
    dealer = await _dealer_record(user)
    return {"user": sanitize_user(user), "dealer": sanitize_doc(dealer) if dealer else None}


# ===========================================================================
# End Dealer Portal
# ===========================================================================


# ===========================================================================
# Distributor Portal — Regional ops, logistics, pricing tiers, BI dashboard
# ===========================================================================

def _is_distributor(user: dict) -> bool:
    return user.get("role") in ("DISTRIBUTOR", "ORG_ADMIN")


class VehicleCreate(BaseModel):
    plate: str
    capacity_tons: float = 0
    model: Optional[str] = None
    active: bool = True


class DriverCreate(BaseModel):
    name: str
    phone: Optional[str] = None
    licence_no: Optional[str] = None
    active: bool = True


class RouteCreate(BaseModel):
    name: str
    origin: str
    destinations: List[str] = []
    distance_km: float = 0
    eta_hours: float = 0


class ShipmentAssign(BaseModel):
    order_id: str
    vehicle_id: str
    driver_id: str
    route_id: Optional[str] = None
    expected_at: Optional[str] = None


class DealerPricingUpdate(BaseModel):
    dealer_id: str
    pricing_tier: Literal["STANDARD", "SILVER", "GOLD", "PLATINUM"]
    credit_limit: float = 0


# ---------- Logistics CRUD ----------
@api.get("/distributor/vehicles")
async def list_vehicles(user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.distributor_vehicles.find({"tenant_id": user["tenant_id"]}).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/distributor/vehicles")
async def create_vehicle(body: VehicleCreate, user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "created_at": now_iso()}
    await db.distributor_vehicles.insert_one(doc)
    return sanitize_doc(doc)


@api.get("/distributor/drivers")
async def list_drivers(user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.distributor_drivers.find({"tenant_id": user["tenant_id"]}).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/distributor/drivers")
async def create_driver(body: DriverCreate, user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "created_at": now_iso()}
    await db.distributor_drivers.insert_one(doc)
    return sanitize_doc(doc)


@api.get("/distributor/routes")
async def list_routes(user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.distributor_routes.find({"tenant_id": user["tenant_id"]}).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/distributor/routes")
async def create_route(body: RouteCreate, user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "created_at": now_iso()}
    await db.distributor_routes.insert_one(doc)
    return sanitize_doc(doc)


@api.get("/distributor/shipments")
async def list_shipments(user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.distributor_shipments.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/distributor/shipments")
async def assign_shipment(body: ShipmentAssign, user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    order = await db.dealer_orders.find_one({"id": body.order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "order_number": order.get("number"), "status": "ASSIGNED",
            "assigned_by": user["email"], "created_at": now_iso()}
    await db.distributor_shipments.insert_one(doc)
    # Advance dealer order tracking
    await db.dealer_orders.update_one({"id": body.order_id}, {
        "$set": {"status": "DISPATCHED", "dispatched_at": now_iso()},
        "$push": {"tracking": {"at": now_iso(), "status": "DISPATCHED — vehicle assigned", "by": user["email"]}}})
    return sanitize_doc(doc)


# ---------- Dealer pricing tiers ----------
@api.post("/distributor/dealer-pricing")
async def set_dealer_pricing(body: DealerPricingUpdate, user: dict = Depends(require_approved)):
    if not (_is_distributor(user) or user.get("role") in ("VENDOR_ADMIN", "VENDOR_STAFF")):
        raise HTTPException(status_code=403, detail="Forbidden")
    res = await db.sales_dealers.update_one({"id": body.dealer_id, "tenant_id": user["tenant_id"]},
        {"$set": {"pricing_tier": body.pricing_tier, "credit_limit": body.credit_limit, "updated_at": now_iso()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Dealer not found")
    return {"ok": True}


# ---------- Distributor KPIs ----------
@api.get("/distributor/kpis")
async def distributor_kpis(user: dict = Depends(require_approved)):
    if not _is_distributor(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    tid = user["tenant_id"]
    today_iso = datetime.now(timezone.utc).date().isoformat()
    month_start = today_iso[:7] + "-01"
    todays_orders = await db.dealer_orders.count_documents({"created_at": {"$gte": today_iso}})
    pending_orders = await db.dealer_orders.count_documents({"status": {"$in": ["PENDING_PAYMENT", "CONFIRMED", "PROCESSING"]}})
    total_dealers = await db.sales_dealers.count_documents({"tenant_id": tid})
    monthly_sales = 0
    async for o in db.dealer_orders.find({"created_at": {"$gte": month_start}, "payment_status": "PAID"}):
        monthly_sales += o.get("total", 0)
    outstanding = 0
    async for o in db.dealer_orders.find({"payment_status": {"$ne": "PAID"}, "status": {"$ne": "CANCELLED"}}):
        outstanding += o.get("total", 0)
    low_stock = await db.stock.count_documents({"tenant_id": tid, "qty_on_hand": {"$lt": 50}}) if "stock" in await db.list_collection_names() else 0
    shipments_in_transit = await db.distributor_shipments.count_documents({"tenant_id": tid, "status": {"$in": ["ASSIGNED", "IN_TRANSIT"]}})
    returns_pending = await db.dealer_returns.count_documents({"status": "OPEN"})
    target_doc = await db.sales_targets.find_one({"tenant_id": tid, "period": today_iso[:7], "user_id": user["id"]})
    target_value = (target_doc or {}).get("target_value", 0)
    target_pct = round(100 * monthly_sales / target_value, 1) if target_value else 0
    items_count = await db.items.count_documents({"tenant_id": tid})
    return {
        "todays_orders": todays_orders, "pending_orders": pending_orders, "total_dealers": total_dealers,
        "monthly_sales": round(monthly_sales, 2), "outstanding": round(outstanding, 2),
        "available_inventory": items_count, "low_stock_alerts": low_stock,
        "shipments_in_transit": shipments_in_transit, "returns_pending": returns_pending,
        "monthly_target": target_value, "target_achievement_pct": target_pct,
        "regional_revenue": round(monthly_sales, 2),
    }


# ---------- Distributor · Vendor plants (source manufacturers) ----------
class VendorPlantCreate(BaseModel):
    name: str
    contact_person: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    gst: Optional[str] = None
    address: Optional[str] = None
    region: Optional[str] = None
    product_categories: Optional[str] = None  # comma-separated
    plant_capacity: Optional[str] = None       # e.g. "50,000 sqm/day"
    kiln_types: Optional[str] = None           # e.g. "Roller, Tunnel"
    tile_sizes: Optional[str] = None           # e.g. "600x600, 800x800, 1200x1200"
    quality_grades: Optional[str] = None       # e.g. "Premium, Standard, Commercial"
    lead_time_days: Optional[int] = None
    notes: Optional[str] = None


def _vendor_plants_role(user: dict) -> bool:
    return user.get("role") in ("DISTRIBUTOR", "ORG_ADMIN", "VENDOR_ADMIN", "VENDOR_STAFF")


@api.get("/distributor/vendor-plants")
async def list_vendor_plants(user: dict = Depends(require_approved)):
    if not _vendor_plants_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    items = await db.distributor_vendor_plants.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/distributor/vendor-plants")
async def create_vendor_plant(body: VendorPlantCreate, request: Request, user: dict = Depends(require_approved)):
    if not _vendor_plants_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    doc = {
        **body.model_dump(),
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "status": "ACTIVE",
        "created_at": now_iso(),
        "created_by": user["id"],
    }
    await db.distributor_vendor_plants.insert_one(doc)
    await log_audit(user, "vendor_plant.create", "vendor_plant", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.delete("/distributor/vendor-plants/{plant_id}")
async def delete_vendor_plant(plant_id: str, request: Request, user: dict = Depends(require_approved)):
    if not _vendor_plants_role(user):
        raise HTTPException(status_code=403, detail="Forbidden")
    r = await db.distributor_vendor_plants.delete_one({"id": plant_id, "tenant_id": user["tenant_id"]})
    if r.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Plant not found")
    await log_audit(user, "vendor_plant.delete", "vendor_plant", plant_id, request=request)
    return {"ok": True}


# ---------- Regional Business Intelligence ----------
@api.get("/distributor/bi")
async def distributor_bi(user: dict = Depends(require_approved)):
    if not (_is_distributor(user) or user.get("role") in ("VENDOR_ADMIN", "VENDOR_STAFF")):
        raise HTTPException(status_code=403, detail="Forbidden")
    tid = user["tenant_id"]
    today_iso = datetime.now(timezone.utc).date().isoformat()
    month_ago = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()

    # Dealer ranking by revenue last 30 days
    dealer_rev = {}
    async for o in db.dealer_orders.find({"created_at": {"$gte": month_ago}, "payment_status": "PAID"}):
        d_id = o.get("dealer_id")
        if d_id:
            dealer_rev[d_id] = dealer_rev.get(d_id, 0) + o.get("total", 0)
    dealers = await db.sales_dealers.find({"tenant_id": tid}).to_list(200)
    dealer_ranking = sorted([
        {"dealer_id": d["id"], "name": d.get("name"), "code": d.get("code"),
          "region": d.get("region"), "revenue": round(dealer_rev.get(d["id"], 0), 2),
          "tier": d.get("pricing_tier", "STANDARD"), "outstanding": d.get("outstanding_balance", 0)}
        for d in dealers
    ], key=lambda x: x["revenue"], reverse=True)

    # Fast vs slow moving products (by qty in paid dealer orders last 30 days)
    product_qty = {}
    async for o in db.dealer_orders.find({"created_at": {"$gte": month_ago}, "payment_status": "PAID"}):
        for line in o.get("lines", []):
            p = line.get("product_id")
            product_qty[p] = product_qty.get(p, 0) + line.get("qty", 0)
    products = []
    for pid, qty in product_qty.items():
        pdoc = await db.catalog.find_one({"id": pid})
        if pdoc:
            products.append({"product_id": pid, "title": pdoc.get("name") or pdoc.get("title"),
                              "qty_moved": qty, "boxes_available": pdoc.get("boxes_available", 0)})
    products = sorted(products, key=lambda x: x["qty_moved"], reverse=True)
    fast_movers = products[:10]
    slow_movers = sorted([p for p in products if p["qty_moved"] > 0], key=lambda x: x["qty_moved"])[:10]

    # Regional inventory health score: (% items with stock > 50) - (% items with stock < 10)
    items = await db.items.find({"tenant_id": tid}).to_list(500)
    healthy = sum(1 for i in items if i.get("qty_on_hand", 0) > 50)
    risky = sum(1 for i in items if i.get("qty_on_hand", 0) < 10)
    total = len(items) or 1
    health_score = round(100 * healthy / total - 50 * risky / total, 1)

    # Predicted stock shortages (linear trend: items where qty_on_hand < monthly_velocity)
    monthly_velocity = {pid: qty for pid, qty in product_qty.items()}
    shortages = []
    for i in items:
        vel = monthly_velocity.get(i.get("id"), 0)
        if i.get("qty_on_hand", 0) > 0 and vel > 0 and i["qty_on_hand"] < vel:
            shortages.append({"item_id": i["id"], "name": i.get("name"),
                                "current": i.get("qty_on_hand", 0), "monthly_velocity": vel,
                                "days_remaining": round(30 * i["qty_on_hand"] / vel, 1)})

    # Demand by region (dealer region → revenue last 30d)
    demand_by_region = {}
    for d in dealers:
        demand_by_region[d.get("region") or "Unknown"] = demand_by_region.get(d.get("region") or "Unknown", 0) + dealer_rev.get(d["id"], 0)

    return {
        "dealer_ranking": dealer_ranking[:20],
        "fast_movers": fast_movers,
        "slow_movers": slow_movers,
        "inventory_health_score": health_score,
        "predicted_shortages": shortages[:20],
        "demand_by_region": demand_by_region,
        "as_of": today_iso,
    }


# ===========================================================================
# End Distributor Portal
# ===========================================================================


# ===========================================================================
# Warehouse Manager Portal
# - Bins, GRN, Picking, Packing, Dispatch, Transfers, Audits, Equipment, Barcode
# ===========================================================================
def _is_warehouse(user: dict) -> bool:
    return user.get("role") in ("WAREHOUSE_MANAGER", "WAREHOUSE_EXECUTIVE", "INVENTORY_MANAGER", "ORG_ADMIN")


def _wh_require(user: dict):
    if not _is_warehouse(user):
        raise HTTPException(status_code=403, detail="Warehouse role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")


async def _next_number(prefix: str, tenant_id: str) -> str:
    """Atomic-ish counter per tenant for GRN/PICK/PACK/DISP/TRF/AUD numbers."""
    key = {"tenant_id": tenant_id, "kind": prefix}
    doc = await db.wh_counters.find_one_and_update(
        key, {"$inc": {"seq": 1}}, upsert=True, return_document=True,
    )
    seq = (doc or {}).get("seq", 1)
    return f"{prefix}-{datetime.now(timezone.utc).year}-{seq:05d}"


# ---------- Models ----------
class BinCreate(BaseModel):
    warehouse_id: str
    code: str
    zone: str
    rack: Optional[str] = None
    level: Optional[str] = None
    capacity: float = 0


class GRNLine(BaseModel):
    item_id: str
    qty_received: float
    unit_cost: float = 0
    batch_number: Optional[str] = None
    bin_id: Optional[str] = None
    qc_status: Literal["PENDING", "PASS", "FAIL"] = "PENDING"


class GRNCreate(BaseModel):
    warehouse_id: str
    po_id: Optional[str] = None
    vendor_name: Optional[str] = None
    received_date: Optional[str] = None
    notes: Optional[str] = None
    lines: List[GRNLine]


class PickLine(BaseModel):
    item_id: str
    qty_required: float
    bin_id: Optional[str] = None
    picked_qty: float = 0


class PickCreate(BaseModel):
    warehouse_id: str
    order_ref: Optional[str] = None  # sales/dealer order number
    order_id: Optional[str] = None
    customer_name: Optional[str] = None
    lines: List[PickLine]


class PickComplete(BaseModel):
    lines: List[PickLine]  # with picked_qty


class PackCreate(BaseModel):
    pick_id: str
    carton_count: int = 1
    weight_kg: float = 0
    dimensions_cm: Optional[str] = None  # "L x W x H"
    notes: Optional[str] = None


class DispatchCreate(BaseModel):
    pack_id: str
    vehicle_no: str
    driver_name: Optional[str] = None
    driver_phone: Optional[str] = None
    eway_bill: Optional[str] = None
    destination: Optional[str] = None
    notes: Optional[str] = None


class TransferLine(BaseModel):
    item_id: str
    qty: float
    batch_number: Optional[str] = None
    unit_cost: float = 0


class TransferCreate(BaseModel):
    from_warehouse_id: str
    to_warehouse_id: str
    lines: List[TransferLine]
    notes: Optional[str] = None


class AuditLine(BaseModel):
    item_id: str
    bin_id: Optional[str] = None
    system_qty: float = 0
    counted_qty: float = 0


class WHAuditCreate(BaseModel):
    warehouse_id: str
    lines: List[AuditLine]
    notes: Optional[str] = None


class EquipmentCreate(BaseModel):
    code: str
    type: Literal["FORKLIFT", "SCANNER", "PALLET_JACK", "CONVEYOR", "REACH_TRUCK"]
    name: Optional[str] = None
    assigned_to: Optional[str] = None
    status: Literal["ACTIVE", "MAINTENANCE", "OFFLINE"] = "ACTIVE"
    last_serviced: Optional[str] = None


class BarcodeScan(BaseModel):
    barcode: str
    action: Literal["RECEIVE", "PICK", "MOVE", "COUNT", "INFO"]
    warehouse_id: Optional[str] = None
    to_warehouse_id: Optional[str] = None
    quantity: float = 1
    reference_id: Optional[str] = None  # GRN/Pick/Transfer id (optional)


# ---------- Bins ----------
@api.get("/warehouse/bins")
async def list_bins(user: dict = Depends(require_approved), warehouse_id: Optional[str] = None):
    _wh_require(user)
    q = {"tenant_id": user["tenant_id"]}
    if warehouse_id:
        q["warehouse_id"] = warehouse_id
    items = await db.warehouse_bins.find(q).sort("code", 1).to_list(2000)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/bins")
async def create_bin(body: BinCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    wh = await db.warehouses.find_one({"id": body.warehouse_id, "tenant_id": user["tenant_id"]})
    if not wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    if await db.warehouse_bins.find_one({"tenant_id": user["tenant_id"], "warehouse_id": body.warehouse_id, "code": body.code}):
        raise HTTPException(status_code=400, detail="Bin code exists in this warehouse")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "warehouse_name": wh["name"], "created_at": now_iso()}
    await db.warehouse_bins.insert_one(doc)
    await log_audit(user, "warehouse.bin.create", "warehouse_bin", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- GRN (Goods Receipt Notes) ----------
@api.get("/warehouse/grns")
async def list_grns(user: dict = Depends(require_approved)):
    _wh_require(user)
    items = await db.warehouse_grns.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/grns")
async def create_wh_grn(body: GRNCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    wh = await db.warehouses.find_one({"id": body.warehouse_id, "tenant_id": user["tenant_id"]})
    if not wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    # Enrich lines with item name & sku
    enriched_lines = []
    for ln in body.lines:
        it = await db.items.find_one({"id": ln.item_id, "tenant_id": user["tenant_id"]})
        if not it:
            raise HTTPException(status_code=404, detail=f"Item {ln.item_id} not found")
        enriched_lines.append({**ln.model_dump(), "item_name": it["name"], "item_sku": it["sku"]})
    doc = {
        "id": str(uuid.uuid4()),
        "number": await _next_number("GRN", user["tenant_id"]),
        "tenant_id": user["tenant_id"],
        "warehouse_id": body.warehouse_id,
        "warehouse_name": wh["name"],
        "po_id": body.po_id,
        "vendor_name": body.vendor_name,
        "received_date": body.received_date or now_iso(),
        "notes": body.notes,
        "lines": enriched_lines,
        "status": "DRAFT",  # DRAFT → POSTED
        "created_by": user["email"],
        "created_at": now_iso(),
    }
    await db.warehouse_grns.insert_one(doc)
    await log_audit(user, "warehouse.grn.create", "warehouse_grn", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/warehouse/grns/{grn_id}/post")
async def post_grn(grn_id: str, request: Request, user: dict = Depends(require_approved)):
    """Post a GRN: apply stock IN movements per line."""
    _wh_require(user)
    grn = await db.warehouse_grns.find_one({"id": grn_id, "tenant_id": user["tenant_id"]})
    if not grn:
        raise HTTPException(status_code=404, detail="GRN not found")
    if grn["status"] == "POSTED":
        raise HTTPException(status_code=400, detail="GRN already posted")
    for ln in grn["lines"]:
        if (ln.get("qc_status") or "PENDING") == "FAIL":
            continue
        await _apply_stock(user["tenant_id"], ln["item_id"], grn["warehouse_id"],
                            ln["qty_received"], ln.get("unit_cost", 0), ln.get("batch_number"))
        await db.stock_movements.insert_one({
            "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "item_id": ln["item_id"], "item_name": ln.get("item_name"), "item_sku": ln.get("item_sku"),
            "warehouse_id": grn["warehouse_id"], "warehouse_name": grn["warehouse_name"],
            "movement_type": "IN", "quantity": ln["qty_received"],
            "batch_number": ln.get("batch_number"), "unit_cost": ln.get("unit_cost", 0),
            "reference_type": "grn", "reference_id": grn_id,
            "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
        })
    await db.warehouse_grns.update_one({"id": grn_id},
        {"$set": {"status": "POSTED", "posted_at": now_iso(), "posted_by": user["email"]}})
    await log_audit(user, "warehouse.grn.post", "warehouse_grn", grn_id, request=request)
    return {"ok": True}


# ---------- Picking ----------
@api.get("/warehouse/picks")
async def list_picks(user: dict = Depends(require_approved)):
    _wh_require(user)
    items = await db.warehouse_picks.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/picks")
async def create_pick(body: PickCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    wh = await db.warehouses.find_one({"id": body.warehouse_id, "tenant_id": user["tenant_id"]})
    if not wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    enriched = []
    for ln in body.lines:
        it = await db.items.find_one({"id": ln.item_id, "tenant_id": user["tenant_id"]})
        if not it:
            raise HTTPException(status_code=404, detail=f"Item {ln.item_id} not found")
        enriched.append({**ln.model_dump(), "item_name": it["name"], "item_sku": it["sku"]})
    doc = {
        "id": str(uuid.uuid4()),
        "number": await _next_number("PICK", user["tenant_id"]),
        "tenant_id": user["tenant_id"],
        "warehouse_id": body.warehouse_id, "warehouse_name": wh["name"],
        "order_ref": body.order_ref, "order_id": body.order_id, "customer_name": body.customer_name,
        "lines": enriched,
        "status": "OPEN",  # OPEN → PICKING → COMPLETED
        "created_by": user["email"], "created_at": now_iso(),
    }
    await db.warehouse_picks.insert_one(doc)
    await log_audit(user, "warehouse.pick.create", "warehouse_pick", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.post("/warehouse/picks/{pick_id}/complete")
async def complete_pick(pick_id: str, body: PickComplete, request: Request, user: dict = Depends(require_approved)):
    """Mark pick complete: post OUT stock movements for picked qty."""
    _wh_require(user)
    pick = await db.warehouse_picks.find_one({"id": pick_id, "tenant_id": user["tenant_id"]})
    if not pick:
        raise HTTPException(status_code=404, detail="Pick not found")
    if pick["status"] == "COMPLETED":
        raise HTTPException(status_code=400, detail="Pick already completed")
    # Update lines with picked qty, post OUT movements
    updated_lines = []
    body_by_item = {ln.item_id: ln.picked_qty for ln in body.lines}
    for ln in pick["lines"]:
        picked = body_by_item.get(ln["item_id"], ln.get("picked_qty", 0))
        if picked > 0:
            await _apply_stock(user["tenant_id"], ln["item_id"], pick["warehouse_id"],
                                -picked, 0, None)
            await db.stock_movements.insert_one({
                "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
                "item_id": ln["item_id"], "item_name": ln.get("item_name"), "item_sku": ln.get("item_sku"),
                "warehouse_id": pick["warehouse_id"], "warehouse_name": pick["warehouse_name"],
                "movement_type": "OUT", "quantity": picked,
                "reference_type": "pick", "reference_id": pick_id,
                "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
            })
        updated_lines.append({**ln, "picked_qty": picked})
    await db.warehouse_picks.update_one({"id": pick_id},
        {"$set": {"status": "COMPLETED", "lines": updated_lines,
                    "completed_at": now_iso(), "completed_by": user["email"]}})
    await log_audit(user, "warehouse.pick.complete", "warehouse_pick", pick_id, request=request)
    return {"ok": True}


# ---------- Packing ----------
@api.get("/warehouse/packs")
async def list_packs(user: dict = Depends(require_approved)):
    _wh_require(user)
    items = await db.warehouse_packs.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/packs")
async def create_pack(body: PackCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    pick = await db.warehouse_picks.find_one({"id": body.pick_id, "tenant_id": user["tenant_id"]})
    if not pick:
        raise HTTPException(status_code=404, detail="Pick not found")
    if pick["status"] != "COMPLETED":
        raise HTTPException(status_code=400, detail="Pick must be COMPLETED before packing")
    doc = {
        "id": str(uuid.uuid4()),
        "number": await _next_number("PACK", user["tenant_id"]),
        "tenant_id": user["tenant_id"],
        "pick_id": body.pick_id, "pick_number": pick["number"],
        "order_ref": pick.get("order_ref"), "customer_name": pick.get("customer_name"),
        "carton_count": body.carton_count,
        "weight_kg": body.weight_kg,
        "dimensions_cm": body.dimensions_cm,
        "notes": body.notes,
        "status": "PACKED",  # PACKED → DISPATCHED
        "barcode": f"PK-{uuid.uuid4().hex[:10].upper()}",
        "created_by": user["email"], "created_at": now_iso(),
    }
    await db.warehouse_packs.insert_one(doc)
    await log_audit(user, "warehouse.pack.create", "warehouse_pack", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- Dispatch ----------
@api.get("/warehouse/dispatches")
async def list_dispatches(user: dict = Depends(require_approved)):
    _wh_require(user)
    items = await db.warehouse_dispatches.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/dispatches")
async def create_dispatch(body: DispatchCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    pack = await db.warehouse_packs.find_one({"id": body.pack_id, "tenant_id": user["tenant_id"]})
    if not pack:
        raise HTTPException(status_code=404, detail="Pack not found")
    if pack["status"] == "DISPATCHED":
        raise HTTPException(status_code=400, detail="Pack already dispatched")
    doc = {
        "id": str(uuid.uuid4()),
        "number": await _next_number("DISP", user["tenant_id"]),
        "tenant_id": user["tenant_id"],
        "pack_id": body.pack_id, "pack_number": pack["number"],
        "order_ref": pack.get("order_ref"), "customer_name": pack.get("customer_name"),
        "vehicle_no": body.vehicle_no, "driver_name": body.driver_name, "driver_phone": body.driver_phone,
        "eway_bill": body.eway_bill, "destination": body.destination, "notes": body.notes,
        "status": "GATE_OUT",
        "gate_out_at": now_iso(),
        "created_by": user["email"], "created_at": now_iso(),
    }
    await db.warehouse_dispatches.insert_one(doc)
    await db.warehouse_packs.update_one({"id": body.pack_id}, {"$set": {"status": "DISPATCHED"}})
    await log_audit(user, "warehouse.dispatch.create", "warehouse_dispatch", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- Transfers ----------
@api.get("/warehouse/transfers")
async def list_transfers(user: dict = Depends(require_approved)):
    _wh_require(user)
    items = await db.warehouse_transfers.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/transfers")
async def create_transfer(body: TransferCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    if body.from_warehouse_id == body.to_warehouse_id:
        raise HTTPException(status_code=400, detail="From and To warehouses must differ")
    from_wh = await db.warehouses.find_one({"id": body.from_warehouse_id, "tenant_id": user["tenant_id"]})
    to_wh = await db.warehouses.find_one({"id": body.to_warehouse_id, "tenant_id": user["tenant_id"]})
    if not from_wh or not to_wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    enriched = []
    for ln in body.lines:
        it = await db.items.find_one({"id": ln.item_id, "tenant_id": user["tenant_id"]})
        if not it:
            raise HTTPException(status_code=404, detail=f"Item {ln.item_id} not found")
        enriched.append({**ln.model_dump(), "item_name": it["name"], "item_sku": it["sku"]})
        # apply: move stock between warehouses
        await _apply_stock(user["tenant_id"], ln.item_id, body.from_warehouse_id, -ln.qty, ln.unit_cost, ln.batch_number)
        await _apply_stock(user["tenant_id"], ln.item_id, body.to_warehouse_id, ln.qty, ln.unit_cost, ln.batch_number)
        await db.stock_movements.insert_one({
            "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
            "item_id": ln.item_id, "item_name": it["name"], "item_sku": it["sku"],
            "warehouse_id": body.from_warehouse_id, "warehouse_name": from_wh["name"],
            "to_warehouse_id": body.to_warehouse_id, "to_warehouse_name": to_wh["name"],
            "movement_type": "TRANSFER", "quantity": ln.qty,
            "batch_number": ln.batch_number, "unit_cost": ln.unit_cost,
            "reference_type": "transfer",
            "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
        })
    doc = {
        "id": str(uuid.uuid4()),
        "number": await _next_number("TRF", user["tenant_id"]),
        "tenant_id": user["tenant_id"],
        "from_warehouse_id": body.from_warehouse_id, "from_warehouse_name": from_wh["name"],
        "to_warehouse_id": body.to_warehouse_id, "to_warehouse_name": to_wh["name"],
        "lines": enriched, "notes": body.notes,
        "status": "POSTED",
        "created_by": user["email"], "created_at": now_iso(),
    }
    await db.warehouse_transfers.insert_one(doc)
    await log_audit(user, "warehouse.transfer.create", "warehouse_transfer", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- Audits (cycle count) ----------
@api.get("/warehouse/audits")
async def list_wh_audits(user: dict = Depends(require_approved)):
    _wh_require(user)
    items = await db.warehouse_audits.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/audits")
async def create_wh_audit(body: WHAuditCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    wh = await db.warehouses.find_one({"id": body.warehouse_id, "tenant_id": user["tenant_id"]})
    if not wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    enriched = []
    total_variance = 0
    for ln in body.lines:
        it = await db.items.find_one({"id": ln.item_id, "tenant_id": user["tenant_id"]})
        if not it:
            raise HTTPException(status_code=404, detail=f"Item {ln.item_id} not found")
        variance = ln.counted_qty - ln.system_qty
        total_variance += variance
        enriched.append({**ln.model_dump(), "item_name": it["name"], "item_sku": it["sku"], "variance": variance})
        # post adjustment movement if variance != 0
        if variance != 0:
            await _apply_stock(user["tenant_id"], ln.item_id, body.warehouse_id, variance, 0, None)
            await db.stock_movements.insert_one({
                "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
                "item_id": ln.item_id, "item_name": it["name"], "item_sku": it["sku"],
                "warehouse_id": body.warehouse_id, "warehouse_name": wh["name"],
                "movement_type": "IN" if variance > 0 else "OUT", "quantity": abs(variance),
                "reference_type": "audit_adjustment",
                "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
            })
    doc = {
        "id": str(uuid.uuid4()),
        "number": await _next_number("AUD", user["tenant_id"]),
        "tenant_id": user["tenant_id"],
        "warehouse_id": body.warehouse_id, "warehouse_name": wh["name"],
        "lines": enriched, "notes": body.notes,
        "total_variance": total_variance,
        "status": "POSTED",
        "created_by": user["email"], "created_at": now_iso(),
    }
    await db.warehouse_audits.insert_one(doc)
    await log_audit(user, "warehouse.audit.create", "warehouse_audit", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- Equipment ----------
@api.get("/warehouse/equipment")
async def list_equipment(user: dict = Depends(require_approved)):
    _wh_require(user)
    items = await db.warehouse_equipment.find({"tenant_id": user["tenant_id"]}).sort("code", 1).to_list(300)
    return [sanitize_doc(i) for i in items]


@api.post("/warehouse/equipment")
async def create_equipment(body: EquipmentCreate, request: Request, user: dict = Depends(require_approved)):
    _wh_require(user)
    if await db.warehouse_equipment.find_one({"tenant_id": user["tenant_id"], "code": body.code}):
        raise HTTPException(status_code=400, detail="Equipment code exists")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "created_at": now_iso()}
    await db.warehouse_equipment.insert_one(doc)
    await log_audit(user, "warehouse.equipment.create", "warehouse_equipment", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


@api.patch("/warehouse/equipment/{eq_id}")
async def update_equipment_status(eq_id: str, body: dict, user: dict = Depends(require_approved)):
    _wh_require(user)
    allowed = {k: v for k, v in body.items() if k in ("status", "assigned_to", "last_serviced", "notes")}
    if not allowed:
        raise HTTPException(status_code=400, detail="No valid fields")
    res = await db.warehouse_equipment.update_one(
        {"id": eq_id, "tenant_id": user["tenant_id"]},
        {"$set": {**allowed, "updated_at": now_iso()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Equipment not found")
    return {"ok": True}


# ---------- Barcode scan ----------
@api.post("/warehouse/barcode/scan")
async def barcode_scan(body: BarcodeScan, request: Request, user: dict = Depends(require_approved)):
    """Real barcode scan endpoint.
    Lookup order: pack barcode → item SKU → bin code → equipment code.
    For RECEIVE/PICK/MOVE/COUNT, applies a stock movement against the resolved item.
    """
    _wh_require(user)
    tid = user["tenant_id"]
    code = body.barcode.strip()
    resolved = None
    # 1. Pack
    pk = await db.warehouse_packs.find_one({"tenant_id": tid, "barcode": code})
    if pk:
        resolved = {"kind": "pack", "id": pk["id"], "number": pk["number"], "status": pk["status"]}
    # 2. Item by SKU
    if not resolved:
        it = await db.items.find_one({"tenant_id": tid, "sku": code})
        if it:
            resolved = {"kind": "item", "id": it["id"], "name": it["name"], "sku": it["sku"]}
    # 3. Bin
    if not resolved:
        bn = await db.warehouse_bins.find_one({"tenant_id": tid, "code": code})
        if bn:
            resolved = {"kind": "bin", "id": bn["id"], "code": bn["code"], "warehouse_id": bn["warehouse_id"]}
    # 4. Equipment
    if not resolved:
        eq = await db.warehouse_equipment.find_one({"tenant_id": tid, "code": code})
        if eq:
            resolved = {"kind": "equipment", "id": eq["id"], "type": eq["type"], "status": eq["status"]}

    if not resolved:
        raise HTTPException(status_code=404, detail=f"Barcode '{code}' not found")

    # Log scan
    await db.warehouse_scans.insert_one({
        "id": str(uuid.uuid4()), "tenant_id": tid,
        "barcode": code, "action": body.action, "resolved_kind": resolved["kind"],
        "resolved_id": resolved.get("id"), "quantity": body.quantity,
        "by": user["email"], "at": now_iso(),
    })

    # If action is item-based and resolved is item → apply stock
    if resolved["kind"] == "item" and body.action in ("RECEIVE", "PICK", "MOVE", "COUNT"):
        if not body.warehouse_id:
            raise HTTPException(status_code=400, detail="warehouse_id required for stock action")
        wh = await db.warehouses.find_one({"id": body.warehouse_id, "tenant_id": tid})
        if not wh:
            raise HTTPException(status_code=404, detail="Warehouse not found")
        if body.action == "RECEIVE":
            await _apply_stock(tid, resolved["id"], body.warehouse_id, body.quantity, 0, None)
            mtype = "IN"
        elif body.action == "PICK":
            await _apply_stock(tid, resolved["id"], body.warehouse_id, -body.quantity, 0, None)
            mtype = "OUT"
        elif body.action == "MOVE":
            if not body.to_warehouse_id:
                raise HTTPException(status_code=400, detail="to_warehouse_id required for MOVE")
            to_wh = await db.warehouses.find_one({"id": body.to_warehouse_id, "tenant_id": tid})
            if not to_wh:
                raise HTTPException(status_code=404, detail="Destination warehouse not found")
            await _apply_stock(tid, resolved["id"], body.warehouse_id, -body.quantity, 0, None)
            await _apply_stock(tid, resolved["id"], body.to_warehouse_id, body.quantity, 0, None)
            mtype = "TRANSFER"
        else:  # COUNT — no movement, just a snapshot
            mtype = None
        if mtype:
            await db.stock_movements.insert_one({
                "id": str(uuid.uuid4()), "tenant_id": tid,
                "item_id": resolved["id"], "item_name": resolved.get("name"), "item_sku": resolved.get("sku"),
                "warehouse_id": body.warehouse_id, "warehouse_name": wh["name"],
                "movement_type": mtype, "quantity": body.quantity,
                "reference_type": "barcode_scan",
                "created_by": user["id"], "created_by_email": user["email"], "created_at": now_iso(),
            })

    return {"ok": True, "resolved": resolved, "action": body.action}


@api.get("/warehouse/scans")
async def list_scans(user: dict = Depends(require_approved), limit: int = 100):
    _wh_require(user)
    items = await db.warehouse_scans.find({"tenant_id": user["tenant_id"]}).sort("at", -1).to_list(limit)
    return [sanitize_doc(i) for i in items]


# ---------- KPIs ----------
@api.get("/warehouse/kpis")
async def warehouse_kpis(user: dict = Depends(require_approved)):
    _wh_require(user)
    tid = user["tenant_id"]
    today = datetime.now(timezone.utc).date().isoformat()
    grn_pending = await db.warehouse_grns.count_documents({"tenant_id": tid, "status": "DRAFT"})
    grn_today = await db.warehouse_grns.count_documents({"tenant_id": tid, "created_at": {"$gte": today}})
    picks_open = await db.warehouse_picks.count_documents({"tenant_id": tid, "status": {"$in": ["OPEN", "PICKING"]}})
    packs_today = await db.warehouse_packs.count_documents({"tenant_id": tid, "created_at": {"$gte": today}})
    dispatches_today = await db.warehouse_dispatches.count_documents({"tenant_id": tid, "created_at": {"$gte": today}})
    transfers_open = await db.warehouse_transfers.count_documents({"tenant_id": tid, "status": {"$ne": "POSTED"}})
    # stock value & low-stock
    items_count = await db.items.count_documents({"tenant_id": tid})
    bals = await db.stock_balances.find({"tenant_id": tid}).to_list(5000)
    stock_value = sum((b.get("quantity", 0) * b.get("avg_cost", 0)) for b in bals)
    total_qty = sum(b.get("quantity", 0) for b in bals)
    # low-stock = items where total stock < reorder_level
    items = await db.items.find({"tenant_id": tid}).to_list(1000)
    qty_by_item = {}
    for b in bals:
        qty_by_item[b["item_id"]] = qty_by_item.get(b["item_id"], 0) + b.get("quantity", 0)
    low_stock = sum(1 for it in items if qty_by_item.get(it["id"], 0) < (it.get("reorder_level", 0) or 0))
    bins_count = await db.warehouse_bins.count_documents({"tenant_id": tid})
    equipment_active = await db.warehouse_equipment.count_documents({"tenant_id": tid, "status": "ACTIVE"})
    equipment_total = await db.warehouse_equipment.count_documents({"tenant_id": tid})
    audits_this_month = await db.warehouse_audits.count_documents({"tenant_id": tid, "created_at": {"$gte": today[:7] + "-01"}})

    return {
        "grn_pending": grn_pending,
        "grn_today": grn_today,
        "picks_open": picks_open,
        "packs_today": packs_today,
        "dispatches_today": dispatches_today,
        "transfers_open": transfers_open,
        "items_count": items_count,
        "stock_value": round(stock_value, 2),
        "total_qty": round(total_qty, 2),
        "low_stock_count": low_stock,
        "bins_count": bins_count,
        "equipment_active": equipment_active,
        "equipment_total": equipment_total,
        "audits_this_month": audits_this_month,
    }


# ---------- Inventory aggregate (by-SKU + bin breakdown) ----------
@api.get("/warehouse/inventory")
async def warehouse_inventory(user: dict = Depends(require_approved), warehouse_id: Optional[str] = None):
    _wh_require(user)
    tid = user["tenant_id"]
    items = await db.items.find({"tenant_id": tid}).to_list(2000)
    bals = await db.stock_balances.find({"tenant_id": tid}).to_list(5000)
    whs = {w["id"]: w["name"] async for w in db.warehouses.find({"tenant_id": tid})}
    by_item = {}
    for b in bals:
        if warehouse_id and b.get("warehouse_id") != warehouse_id:
            continue
        e = by_item.setdefault(b["item_id"], {"total": 0, "locations": []})
        e["total"] += b.get("quantity", 0)
        e["locations"].append({
            "warehouse_id": b.get("warehouse_id"),
            "warehouse_name": whs.get(b.get("warehouse_id")),
            "batch_number": b.get("batch_number"),
            "quantity": b.get("quantity", 0),
            "avg_cost": b.get("avg_cost", 0),
        })
    out = []
    for it in items:
        e = by_item.get(it["id"], {"total": 0, "locations": []})
        out.append({
            "item_id": it["id"], "sku": it["sku"], "name": it["name"], "unit": it.get("unit"),
            "item_type": it.get("item_type"), "reorder_level": it.get("reorder_level", 0),
            "standard_cost": it.get("standard_cost", 0),
            "total_qty": e["total"],
            "below_reorder": e["total"] < (it.get("reorder_level", 0) or 0),
            "locations": e["locations"],
        })
    out.sort(key=lambda x: x["sku"])
    return out


# ===========================================================================
# End Warehouse Manager Portal
# ===========================================================================


# ===========================================================================
# TileSphere Platform Engine
# - Super Admin configures Plans / Roles / Permissions / Pricing / Hierarchy
# - Public endpoints power the marketing landing page + portal pages
# ===========================================================================

# Default seed values for the platform engine (only seeded once)
DEFAULT_PLATFORM_PLANS = [
    # ---------- Free trial plans (one per portal) — configurable by Super Admin only ----------
    {
        "code": "TRIAL_ORG", "name": "Organization · Free trial", "tagline": "14-day full-featured trial for manufacturers",
        "base_price_monthly": 0, "base_price_yearly": 0, "currency": "INR",
        "storage_gb": 5, "ai_credits": 0, "max_users_default": 5,
        "marketplace_access": False, "support_level": "Community", "trial_days": 14,
        "features": ["All Premium modules", "5 GB storage", "Up to 5 users", "14 days", "No credit card required"],
        "highlight": False, "active": True, "sort_order": 0,
        "is_trial": True, "trial_portal": "ORGANIZATION", "trial_grace_days": 3,
        "trial_max_users": 5, "trial_max_transactions": 500,
    },
    {
        "code": "TRIAL_DIST", "name": "Distributor · Free trial", "tagline": "14-day trial for distributors",
        "base_price_monthly": 0, "base_price_yearly": 0, "currency": "INR",
        "storage_gb": 2, "ai_credits": 0, "max_users_default": 3,
        "marketplace_access": False, "support_level": "Community", "trial_days": 14,
        "features": ["Distributor portal", "Sales & inventory tracking", "2 GB storage", "3 users", "14 days"],
        "highlight": False, "active": True, "sort_order": 0,
        "is_trial": True, "trial_portal": "DISTRIBUTOR", "trial_grace_days": 3,
        "trial_max_users": 3, "trial_max_transactions": 200,
    },
    {
        "code": "TRIAL_VENDOR", "name": "Vendor · Free trial", "tagline": "14-day trial for vendors",
        "base_price_monthly": 0, "base_price_yearly": 0, "currency": "INR",
        "storage_gb": 2, "ai_credits": 0, "max_users_default": 3,
        "marketplace_access": True, "support_level": "Community", "trial_days": 14,
        "features": ["Vendor portal", "Marketplace listing", "Order fulfilment", "2 GB storage", "3 users", "14 days"],
        "highlight": False, "active": True, "sort_order": 0,
        "is_trial": True, "trial_portal": "VENDOR", "trial_grace_days": 3,
        "trial_max_users": 3, "trial_max_transactions": 200,
    },
    {
        "code": "BASIC", "name": "Basic", "tagline": "For small teams getting started",
        "base_price_monthly": 1499, "base_price_yearly": 14990, "currency": "INR",
        "storage_gb": 10, "ai_credits": 0, "max_users_default": 10,
        "marketplace_access": False, "support_level": "Email · 24h", "trial_days": 14,
        "features": ["Core ERP", "Inventory & GRN", "Basic CRM", "Email support", "10 GB storage"],
        "highlight": False, "active": True, "sort_order": 1,
    },
    {
        "code": "PREMIUM", "name": "Premium", "tagline": "For growing manufacturers",
        "base_price_monthly": 4999, "base_price_yearly": 49990, "currency": "INR",
        "storage_gb": 100, "ai_credits": 0, "max_users_default": 50,
        "marketplace_access": True, "support_level": "Email + Chat · 4h", "trial_days": 21,
        "features": ["Everything in Basic", "Production tracking", "Distributor & Dealer portals", "Marketplace listings", "Advanced analytics", "100 GB storage"],
        "highlight": True, "active": True, "sort_order": 2,
    },
    {
        "code": "ENTERPRISE", "name": "Enterprise", "tagline": "For multi-plant operations",
        "base_price_monthly": 14999, "base_price_yearly": 149990, "currency": "INR",
        "storage_gb": 1000, "ai_credits": 0, "max_users_default": 250,
        "marketplace_access": True, "support_level": "Dedicated CSM · 1h SLA", "trial_days": 30,
        "features": ["Everything in Premium", "Multi-plant", "Tally / SAP sync", "Custom workflows", "Branded portal", "API access", "1 TB storage", "Premium SLA"],
        "highlight": False, "active": True, "sort_order": 3,
    },
]

# Role engine — full configurable hierarchy
DEFAULT_PLATFORM_ROLES = [
    # Organization tree
    {"code": "ORG_ADMIN", "name": "Org Admin", "parent_code": None, "portal": "ORGANIZATION", "icon": "ShieldCheck",
     "max_children": 50, "base_cost_per_user": 0, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "delete", "approve", "export", "reports", "settings", "api", "workflow", "billing"], "landing_visible": True, "sort_order": 1},
    {"code": "SALES_MARKETING_MANAGER", "name": "Sales & Marketing Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Megaphone",
     "max_children": 15, "base_cost_per_user": 0, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "approve", "reports", "crm", "marketplace"], "landing_visible": True, "sort_order": 2},
    {"code": "SALES_EXECUTIVE", "name": "Sales / Marketing Executive", "parent_code": "SALES_MARKETING_MANAGER", "portal": "ORGANIZATION", "icon": "Users",
     "max_children": 0, "base_cost_per_user": 299, "min_in_basic": 1, "max_in_basic": 5, "min_in_premium": 1, "max_in_premium": 15, "min_in_enterprise": 1, "max_in_enterprise": 100,
     "permissions": ["view", "create", "edit", "crm"], "landing_visible": True, "sort_order": 3},
    {"code": "PRODUCTION_MANAGER", "name": "Production Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Factory",
     "max_children": 12, "base_cost_per_user": 0, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "approve", "production", "reports"], "landing_visible": True, "sort_order": 4},
    {"code": "LAB", "name": "Lab", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "FlaskConical",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 1, "max_in_basic": 2, "min_in_premium": 1, "max_in_premium": 4, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "production"], "landing_visible": True, "sort_order": 5},
    {"code": "QC_QA", "name": "QC / QA", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "BadgeCheck",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 1, "max_in_basic": 2, "min_in_premium": 1, "max_in_premium": 4, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "production"], "landing_visible": True, "sort_order": 6},
    {"code": "G_LINE", "name": "G Line", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "Workflow",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 0, "max_in_basic": 0, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "production"], "landing_visible": True, "sort_order": 7},
    {"code": "G_PREPARATION", "name": "G Preparation", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "Hammer",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 0, "max_in_basic": 0, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "production"], "landing_visible": False, "sort_order": 8},
    {"code": "POLISHING", "name": "Polishing", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "Sparkles",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 0, "max_in_basic": 0, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "production"], "landing_visible": False, "sort_order": 9},
    {"code": "DESIGN", "name": "Design", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "Palette",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 0, "max_in_basic": 0, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 10,
     "permissions": ["view", "create", "edit", "production"], "landing_visible": False, "sort_order": 10},
    {"code": "KILN", "name": "Kiln", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "Flame",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 0, "max_in_basic": 0, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 10,
     "permissions": ["view", "create", "edit", "production"], "landing_visible": False, "sort_order": 11},
    {"code": "MAINTENANCE_ELECTRICAL", "name": "Maintenance · Electrical", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "Zap",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 0, "max_in_basic": 0, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 10,
     "permissions": ["view", "create", "edit"], "landing_visible": False, "sort_order": 12},
    {"code": "MAINTENANCE_MECHANICAL", "name": "Maintenance · Mechanical", "parent_code": "PRODUCTION_MANAGER", "portal": "ORGANIZATION", "icon": "Wrench",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 0, "max_in_basic": 0, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 10,
     "permissions": ["view", "create", "edit"], "landing_visible": False, "sort_order": 13},

    {"code": "WAREHOUSE_MANAGER", "name": "Warehouse Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Boxes",
     "max_children": 5, "base_cost_per_user": 0, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "warehouse", "inventory"], "landing_visible": True, "sort_order": 14},
    {"code": "WAREHOUSE_EXECUTIVE", "name": "Warehouse Executive", "parent_code": "WAREHOUSE_MANAGER", "portal": "ORGANIZATION", "icon": "PackageCheck",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "warehouse"], "landing_visible": True, "sort_order": 15},

    {"code": "STORE_MANAGER", "name": "Store Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Store",
     "max_children": 5, "base_cost_per_user": 0, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "inventory"], "landing_visible": True, "sort_order": 16},
    {"code": "STORE_EXECUTIVE", "name": "Store Executive", "parent_code": "STORE_MANAGER", "portal": "ORGANIZATION", "icon": "Users",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit"], "landing_visible": True, "sort_order": 17},

    {"code": "PURCHASE_MANAGER", "name": "Purchase Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "ShoppingCart",
     "max_children": 5, "base_cost_per_user": 0, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "approve"], "landing_visible": True, "sort_order": 18},
    {"code": "PURCHASE_EXECUTIVE", "name": "Purchase Executive", "parent_code": "PURCHASE_MANAGER", "portal": "ORGANIZATION", "icon": "Users",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit"], "landing_visible": True, "sort_order": 19},

    {"code": "FINANCE_MANAGER", "name": "Finance Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Wallet",
     "max_children": 5, "base_cost_per_user": 0, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "approve", "billing", "reports"], "landing_visible": True, "sort_order": 20},
    {"code": "FINANCE_EXECUTIVE", "name": "Finance Executive", "parent_code": "FINANCE_MANAGER", "portal": "ORGANIZATION", "icon": "Users",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "billing"], "landing_visible": True, "sort_order": 21},

    {"code": "DISPATCH_MANAGER", "name": "Dispatch Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Truck",
     "max_children": 5, "base_cost_per_user": 0, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit"], "landing_visible": True, "sort_order": 22},
    {"code": "DISPATCH_EXECUTIVE", "name": "Dispatch Executive", "parent_code": "DISPATCH_MANAGER", "portal": "ORGANIZATION", "icon": "Users",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit"], "landing_visible": True, "sort_order": 23},

    # Missing sub-roles used by seeded demo users
    {"code": "INVENTORY_MANAGER", "name": "Inventory Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Boxes",
     "max_children": 10, "base_cost_per_user": 299, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 10,
     "permissions": ["view", "create", "edit", "approve"], "landing_visible": True, "sort_order": 15},
    {"code": "QC_MANAGER", "name": "Quality Control Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "ShieldCheck",
     "max_children": 10, "base_cost_per_user": 299, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 10,
     "permissions": ["view", "create", "edit", "approve"], "landing_visible": True, "sort_order": 16},
    {"code": "HR_MANAGER", "name": "HR Manager", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "Users",
     "max_children": 10, "base_cost_per_user": 249, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit"], "landing_visible": True, "sort_order": 17},
    {"code": "ACCOUNTS_EXECUTIVE", "name": "Accounts Executive", "parent_code": "FINANCE_MANAGER", "portal": "ORGANIZATION", "icon": "Users",
     "max_children": 0, "base_cost_per_user": 199, "min_in_basic": 0, "max_in_basic": 2, "min_in_premium": 1, "max_in_premium": 5, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit"], "landing_visible": True, "sort_order": 25},

    # Chartered Accountant (CA) — read-only + can create audit notes; scoped to CA Audit page only
    {"code": "CA", "name": "Chartered Accountant", "parent_code": "ORG_ADMIN", "portal": "ORGANIZATION", "icon": "ScrollText",
     "max_children": 0, "base_cost_per_user": 499, "min_in_basic": 0, "max_in_basic": 1, "min_in_premium": 0, "max_in_premium": 2, "min_in_enterprise": 0, "max_in_enterprise": 5,
     "permissions": ["view", "audit_create", "reports"], "landing_visible": True, "sort_order": 24},

    # Distributor tree
    {"code": "DISTRIBUTOR", "name": "Distributor", "parent_code": None, "portal": "DISTRIBUTOR", "icon": "Network",
     "max_children": 20, "base_cost_per_user": 0, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 1, "min_in_enterprise": 1, "max_in_enterprise": 1,
     "permissions": ["view", "create", "edit", "approve", "reports", "billing"], "landing_visible": True, "sort_order": 100},
    {"code": "DIST_SALES_EXECUTIVE", "name": "Sales Executive", "parent_code": "DISTRIBUTOR", "portal": "DISTRIBUTOR", "icon": "Users",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 1, "max_in_basic": 2, "min_in_premium": 1, "max_in_premium": 8, "min_in_enterprise": 1, "max_in_enterprise": 50,
     "permissions": ["view", "create", "edit", "crm"], "landing_visible": True, "sort_order": 101},
    {"code": "DIST_FINANCE_EXECUTIVE", "name": "Finance Executive", "parent_code": "DISTRIBUTOR", "portal": "DISTRIBUTOR", "icon": "Wallet",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit", "billing"], "landing_visible": True, "sort_order": 102},
    {"code": "DIST_PURCHASE_EXECUTIVE", "name": "Purchase Executive", "parent_code": "DISTRIBUTOR", "portal": "DISTRIBUTOR", "icon": "ShoppingCart",
     "max_children": 0, "base_cost_per_user": 249, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 3, "min_in_enterprise": 1, "max_in_enterprise": 20,
     "permissions": ["view", "create", "edit"], "landing_visible": True, "sort_order": 103},

    # Vendor (inherits org hierarchy dynamically — but root has its own code)
    {"code": "VENDOR_ADMIN", "name": "Vendor Admin", "parent_code": None, "portal": "VENDOR", "icon": "Building2",
     "max_children": 50, "base_cost_per_user": 0, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 2, "min_in_enterprise": 1, "max_in_enterprise": 5,
     "permissions": ["view", "create", "edit", "delete", "approve", "export", "reports", "settings", "marketplace"], "landing_visible": True, "sort_order": 200},

    # Dealer
    {"code": "DEALER", "name": "Dealer", "parent_code": None, "portal": "DEALER", "icon": "Store",
     "max_children": 0, "base_cost_per_user": 0, "min_in_basic": 1, "max_in_basic": 1, "min_in_premium": 1, "max_in_premium": 1, "min_in_enterprise": 1, "max_in_enterprise": 1,
     "permissions": ["view", "create", "edit", "marketplace"], "landing_visible": True, "sort_order": 300},
]

DEFAULT_PRICING_CONFIG = {
    "currency": "INR",
    "storage_per_extra_gb": 5,
    "integration_price": 999,
    "marketplace_addon": 1499,
    "yearly_discount_percent": 17,  # 2 months free
    "tax_percent": 18,
}


async def _seed_platform_engine():
    """Idempotent seed for plans, roles, pricing config.
    Plans + pricing config are upserted (not just create-if-absent) so admin-config changes flow downstream.
    Roles are only inserted if absent (admins can edit via UI).
    """
    for p in DEFAULT_PLATFORM_PLANS:
        # Upsert plan defaults — but preserve existing id + updated_at if record exists
        existing = await db.platform_plans.find_one({"code": p["code"]})
        if existing:
            await db.platform_plans.update_one(
                {"code": p["code"]},
                {"$set": {**p, "updated_at": now_iso()}})
        else:
            await db.platform_plans.insert_one({**p, "id": str(uuid.uuid4()), "created_at": now_iso()})
    for r in DEFAULT_PLATFORM_ROLES:
        if not await db.platform_roles.find_one({"code": r["code"]}):
            await db.platform_roles.insert_one({**r, "id": str(uuid.uuid4()), "active": True, "created_at": now_iso()})
    # Pricing config — upsert so removed keys (ai_credit_pack_per_1000) get cleaned
    await db.platform_config.update_one(
        {"key": "pricing"},
        {"$set": {"value": DEFAULT_PRICING_CONFIG, "updated_at": now_iso()}},
        upsert=True)


# ---------- Public endpoints (no auth) ----------
@api.get("/platform/public/plans")
async def public_plans():
    items = await db.platform_plans.find({"active": True}).sort("sort_order", 1).to_list(50)
    return [sanitize_doc(i) for i in items]


@api.get("/platform/public/roles")
async def public_roles(portal: Optional[str] = None):
    q = {"active": True, "portal": {"$ne": "ADMIN"}}
    if portal:
        q["portal"] = portal
    items = await db.platform_roles.find(q).sort("sort_order", 1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.get("/platform/public/pricing")
async def public_pricing():
    cfg = await db.platform_config.find_one({"key": "pricing"})
    return (cfg or {}).get("value", DEFAULT_PRICING_CONFIG)


@api.get("/platform/public/hierarchy")
async def public_hierarchy(portal: Optional[str] = None):
    """Returns a tree structure of roles for the visual hierarchy explorer.
    Super Admin / ADMIN portal roles are intentionally excluded from public view."""
    q = {"active": True, "portal": {"$ne": "ADMIN"}}
    if portal:
        q["portal"] = portal
    roles = await db.platform_roles.find(q).sort("sort_order", 1).to_list(500)
    roles = [sanitize_doc(r) for r in roles]
    by_code = {r["code"]: {**r, "children": []} for r in roles}
    roots = []
    for r in roles:
        if r.get("parent_code") and r["parent_code"] in by_code:
            by_code[r["parent_code"]]["children"].append(by_code[r["code"]])
        else:
            roots.append(by_code[r["code"]])
    return roots


# ---------- Public lead capture (subscription builder result) ----------
class SubscriptionLead(BaseModel):
    plan_code: str
    billing_cycle: Literal["MONTHLY", "YEARLY"] = "MONTHLY"
    portal: str  # ORGANIZATION / DISTRIBUTOR / VENDOR
    role_config: List[dict]  # [{role_code, count}]
    addons: Optional[dict] = None  # {storage_extra_gb, ai_credit_packs, integrations, marketplace}
    total_price: float
    company_name: str
    contact_name: str
    email: EmailStr
    phone: Optional[str] = None
    message: Optional[str] = None


@api.post("/platform/public/leads")
async def submit_lead(body: SubscriptionLead):
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "status": "NEW",
            "source": "subscription_builder", "created_at": now_iso()}
    await db.platform_leads.insert_one(doc)
    return {"ok": True, "lead_id": doc["id"]}


# ---------- Subscription pipeline (Stripe checkout → super admin approval → contract + notify) ----------
class SubscriptionCheckoutInit(BaseModel):
    plan_code: str
    billing_cycle: Literal["MONTHLY", "YEARLY"] = "MONTHLY"
    portal: Literal["ORGANIZATION", "DISTRIBUTOR", "VENDOR"]
    addons: Optional[dict] = None
    company_name: str
    contact_name: str
    email: EmailStr
    phone: Optional[str] = None
    message: Optional[str] = None
    origin_url: str  # frontend origin


@api.post("/platform/public/subscriptions/checkout")
async def subscription_checkout(body: SubscriptionCheckoutInit, http_request: Request):
    """Create a Stripe Checkout Session for a new subscription.
    Stores a `platform_subscriptions` row in PENDING_PAYMENT state.
    """
    if not STRIPE_API_KEY:
        raise HTTPException(status_code=500, detail="Stripe is not configured")
    plan = await db.platform_plans.find_one({"code": body.plan_code, "active": True})
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    if plan.get("is_trial"):
        raise HTTPException(status_code=400, detail="Free trial plans cannot be purchased via checkout. Sign up for the trial from the Free Trial signup form.")

    # Authoritative quote
    quote_req = PriceQuoteReq(
        plan_code=body.plan_code,
        billing_cycle=body.billing_cycle,
        role_counts={},
        addons=body.addons or {},
    )
    quote = await price_quote(quote_req)
    total = float(quote["total"])
    if total <= 0:
        raise HTTPException(status_code=400, detail="Total amount is zero — please pick a paid plan.")

    sub_id = str(uuid.uuid4())
    host_url = str(http_request.base_url).rstrip("/")
    webhook_url = f"{host_url}/api/webhook/stripe"
    stripe_checkout = StripeCheckout(api_key=STRIPE_API_KEY, webhook_url=webhook_url)

    origin = body.origin_url.rstrip("/")
    success_url = f"{origin}/portals/{body.portal.lower()}/subscribe/success?session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{origin}/portals/{body.portal.lower()}#subscription"

    req = CheckoutSessionRequest(
        amount=total, currency="inr",
        success_url=success_url, cancel_url=cancel_url,
        metadata={"subscription_id": sub_id, "plan_code": body.plan_code, "portal": body.portal,
                  "company_name": body.company_name, "billing_cycle": body.billing_cycle},
    )
    session = await stripe_checkout.create_checkout_session(req)

    sub_doc = {
        "id": sub_id,
        "plan_code": body.plan_code,
        "billing_cycle": body.billing_cycle,
        "portal": body.portal,
        "addons": body.addons or {},
        "subtotal": float(quote["subtotal"]),
        "discount": float(quote["discount"]),
        "tax": float(quote["tax"]),
        "total_price": total,
        "currency": quote["currency"],
        "quote_breakdown": quote["breakdown"],
        "company_name": body.company_name,
        "contact_name": body.contact_name,
        "email": body.email,
        "phone": body.phone,
        "message": body.message,
        "status": "PENDING_PAYMENT",  # PENDING_PAYMENT → PAID → PENDING_APPROVAL → ACTIVE / REJECTED
        "stripe_session_id": session.session_id,
        "contract_pdf_path": None,
        "tenant_id": None,
        "created_at": now_iso(),
    }
    await db.platform_subscriptions.insert_one(sub_doc)
    await db.payment_transactions.insert_one({
        "id": str(uuid.uuid4()), "session_id": session.session_id, "subscription_id": sub_id,
        "amount": total, "currency": "inr", "payment_status": "initiated", "status": "open",
        "user_email": body.email,
        "metadata": {"subscription_id": sub_id}, "created_at": now_iso(),
    })
    return {"url": session.url, "session_id": session.session_id, "subscription_id": sub_id}


# ---------- Authenticated org subscription checkout (for logged-in Org Admin) ----------
class OrgSubscribeCheckoutInit(BaseModel):
    plan_code: str
    billing_cycle: Literal["MONTHLY", "YEARLY"] = "YEARLY"
    addons: Optional[dict] = None
    origin_url: str


@api.post("/org/subscribe/checkout")
async def org_subscribe_checkout(body: OrgSubscribeCheckoutInit, http_request: Request, user: dict = Depends(require_approved)):
    """Authenticated in-portal checkout for Org Admin.
    Auto-fills tenant/contact info from logged-in user. Creates a Stripe session and
    stores platform_subscriptions row bound to the current tenant.
    """
    if user["role"] not in ("ORG_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(status_code=403, detail="Only Org Admin can purchase subscriptions")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant is required")
    if not STRIPE_API_KEY:
        raise HTTPException(status_code=500, detail="Stripe is not configured")
    plan = await db.platform_plans.find_one({"code": body.plan_code.upper(), "active": True})
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    if plan.get("is_trial"):
        raise HTTPException(status_code=400, detail="Free trial plans cannot be purchased via checkout. Choose a paid plan (Basic, Premium or Enterprise).")

    tenant = await db.tenants.find_one({"id": user["tenant_id"]}) or {}
    branding = tenant.get("branding") or {}
    company_name = branding.get("company_name") or tenant.get("name") or user.get("company_name") or "Organization"

    quote_req = PriceQuoteReq(
        plan_code=body.plan_code.upper(),
        billing_cycle=body.billing_cycle,
        role_counts={},
        addons=body.addons or {},
    )
    quote = await price_quote(quote_req)
    total = float(quote["total"])
    if total <= 0:
        raise HTTPException(status_code=400, detail="Total amount is zero — nothing to charge. Please pick a paid plan or add billable addons.")

    sub_id = str(uuid.uuid4())
    host_url = str(http_request.base_url).rstrip("/")
    webhook_url = f"{host_url}/api/webhook/stripe"
    stripe_checkout = StripeCheckout(api_key=STRIPE_API_KEY, webhook_url=webhook_url)

    origin = (body.origin_url or host_url).rstrip("/")
    success_url = f"{origin}/org/subscription?session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{origin}/org/subscription"

    req = CheckoutSessionRequest(
        amount=total, currency="inr",
        success_url=success_url, cancel_url=cancel_url,
        metadata={"subscription_id": sub_id, "plan_code": body.plan_code.upper(),
                  "portal": "ORGANIZATION", "tenant_id": user["tenant_id"],
                  "company_name": company_name, "billing_cycle": body.billing_cycle,
                  "source": "org_admin_portal"},
    )
    session = await stripe_checkout.create_checkout_session(req)

    sub_doc = {
        "id": sub_id,
        "plan_code": body.plan_code.upper(),
        "billing_cycle": body.billing_cycle,
        "portal": "ORGANIZATION",
        "addons": body.addons or {},
        "subtotal": float(quote["subtotal"]),
        "discount": float(quote["discount"]),
        "tax": float(quote["tax"]),
        "total_price": total,
        "currency": quote["currency"],
        "quote_breakdown": quote["breakdown"],
        "company_name": company_name,
        "contact_name": user.get("full_name") or user.get("email"),
        "email": user["email"],
        "phone": user.get("phone"),
        "message": None,
        "source": "org_admin_portal",
        "tenant_id": user["tenant_id"],
        "status": "PENDING_PAYMENT",
        "stripe_session_id": session.session_id,
        "contract_pdf_path": None,
        "created_at": now_iso(),
    }
    await db.platform_subscriptions.insert_one(sub_doc)
    await db.payment_transactions.insert_one({
        "id": str(uuid.uuid4()), "session_id": session.session_id, "subscription_id": sub_id,
        "amount": total, "currency": "inr", "payment_status": "initiated", "status": "open",
        "user_email": user["email"], "tenant_id": user["tenant_id"],
        "metadata": {"subscription_id": sub_id, "tenant_id": user["tenant_id"]},
        "created_at": now_iso(),
    })
    return {"url": session.url, "session_id": session.session_id, "subscription_id": sub_id}


@api.get("/org/subscribe/status/{session_id}")
async def org_subscribe_status(session_id: str, user: dict = Depends(require_approved)):
    """Authenticated poll for in-portal checkout status."""
    tx = await db.payment_transactions.find_one({"session_id": session_id})
    if not tx:
        raise HTTPException(status_code=404, detail="Payment session not found")
    if tx.get("tenant_id") and user.get("tenant_id") and tx["tenant_id"] != user["tenant_id"] and user["role"] != "SUPER_ADMIN":
        raise HTTPException(status_code=403, detail="Not allowed")
    if tx.get("payment_status") != "paid":
        stripe_checkout = StripeCheckout(api_key=STRIPE_API_KEY, webhook_url="")
        st = await stripe_checkout.get_checkout_status(session_id)
        await db.payment_transactions.update_one({"session_id": session_id}, {"$set": {
            "payment_status": st.payment_status, "status": st.status, "amount_total": st.amount_total,
            "checked_at": now_iso()}})
        if st.payment_status == "paid":
            sub = await db.platform_subscriptions.find_one({"stripe_session_id": session_id})
            if sub and sub.get("status") == "PENDING_PAYMENT":
                await db.platform_subscriptions.update_one({"id": sub["id"]}, {"$set": {
                    "status": "PENDING_APPROVAL", "paid_at": now_iso()}})
    sub = await db.platform_subscriptions.find_one({"stripe_session_id": session_id})
    return {
        "payment_status": (await db.payment_transactions.find_one({"session_id": session_id}) or {}).get("payment_status"),
        "subscription_id": (sub or {}).get("id"),
        "subscription_status": (sub or {}).get("status"),
        "plan_code": (sub or {}).get("plan_code"),
    }


@api.get("/platform/public/subscriptions/status/{session_id}")
async def subscription_checkout_status(session_id: str):
    """Poll status; on Stripe `paid`, mark the subscription PENDING_APPROVAL."""
    tx = await db.payment_transactions.find_one({"session_id": session_id})
    if not tx:
        raise HTTPException(status_code=404, detail="Payment session not found")
    if tx.get("payment_status") == "paid":
        sub = await db.platform_subscriptions.find_one({"stripe_session_id": session_id})
        return {"payment_status": "paid", "status": "complete", "subscription_id": (sub or {}).get("id"), "subscription_status": (sub or {}).get("status")}
    stripe_checkout = StripeCheckout(api_key=STRIPE_API_KEY, webhook_url="")
    st = await stripe_checkout.get_checkout_status(session_id)
    await db.payment_transactions.update_one({"session_id": session_id}, {"$set": {
        "payment_status": st.payment_status, "status": st.status, "amount_total": st.amount_total,
        "checked_at": now_iso()}})
    if st.payment_status == "paid" and tx.get("payment_status") != "paid":
        sub = await db.platform_subscriptions.find_one({"stripe_session_id": session_id})
        if sub and sub.get("status") == "PENDING_PAYMENT":
            await db.platform_subscriptions.update_one({"id": sub["id"]}, {"$set": {
                "status": "PENDING_APPROVAL", "paid_at": now_iso()}})
    sub = await db.platform_subscriptions.find_one({"stripe_session_id": session_id})
    return {"payment_status": st.payment_status, "status": st.status,
            "subscription_id": (sub or {}).get("id"), "subscription_status": (sub or {}).get("status")}


@api.get("/platform/subscriptions")
async def admin_list_subscriptions(user: dict = Depends(require_approved), status: Optional[str] = None):
    _require_super(user)
    q = {}
    if status:
        q["status"] = status
    items = await db.platform_subscriptions.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/platform/subscriptions/{sub_id}/approve")
async def admin_approve_subscription(sub_id: str, user: dict = Depends(require_approved)):
    """Generate contract PDF, mark ACTIVE, send in-app notification to customer email."""
    _require_super(user)
    sub = await db.platform_subscriptions.find_one({"id": sub_id})
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if sub["status"] not in ("PENDING_APPROVAL", "PENDING_PAYMENT"):
        raise HTTPException(status_code=400, detail=f"Subscription is {sub['status']} — cannot approve")
    plan = await db.platform_plans.find_one({"code": sub["plan_code"]})
    if not plan:
        raise HTTPException(status_code=404, detail="Plan vanished")
    included_roles = await db.platform_roles.find({"active": True, "portal": sub["portal"]}).sort("sort_order", 1).to_list(500)

    # Generate PDF
    from contract_pdf import generate_contract_pdf
    pdf_path = generate_contract_pdf(sub, plan, included_roles)

    # Prefer tenant_id already set on the subscription (in-portal renewals), else attach by email.
    tenant_id = sub.get("tenant_id")
    existing_user = None
    if not tenant_id:
        existing_user = await db.users.find_one({"email": sub["email"]})
        tenant_id = existing_user.get("tenant_id") if existing_user else None

    approved_at = now_iso()

    # ---- Auto-provision tenant + admin user if none exists yet ----
    admin_role_map = {"ORGANIZATION": "ORG_ADMIN", "VENDOR": "VENDOR_ADMIN", "DISTRIBUTOR": "DISTRIBUTOR"}
    portal = (sub.get("portal") or "ORGANIZATION").upper()
    admin_role = admin_role_map.get(portal, "ORG_ADMIN")
    dummy_password = "timesphere@2026"
    provisioned = {"tenant_created": False, "user_created": False}

    if not tenant_id:
        # Create tenant with slug from company name
        base_slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in sub["company_name"]).strip("-")
        base_slug = "-".join(filter(None, base_slug.split("-")))[:40] or "tenant"
        slug = base_slug
        i = 0
        while await db.tenants.find_one({"slug": slug}):
            i += 1
            slug = f"{base_slug}-{i}"
        tenant_id = str(uuid.uuid4())
        await db.tenants.insert_one({
            "id": tenant_id, "name": sub["company_name"], "slug": slug,
            "status": "APPROVED", "contact_email": sub["email"], "contact_phone": sub.get("phone"),
            "branding": {"company_name": sub["company_name"]},
            "created_at": approved_at, "updated_at": approved_at,
        })
        provisioned["tenant_created"] = True
    if not existing_user:
        existing_user = await db.users.find_one({"email": sub["email"]})
    if not existing_user:
        existing_user = {
            "id": str(uuid.uuid4()), "email": sub["email"],
            "full_name": sub.get("contact_name") or sub["company_name"],
            "phone": sub.get("phone"),
            "role": admin_role, "tenant_id": tenant_id,
            "account_status": "APPROVED", "price_access": True,
            "password_hash": hash_password(dummy_password),
            "mfa_enabled": False, "created_at": approved_at, "updated_at": approved_at,
        }
        await db.users.insert_one(existing_user)
        provisioned["user_created"] = True
    else:
        # Ensure user is attached to this tenant + approved
        await db.users.update_one({"id": existing_user["id"]}, {"$set": {
            "tenant_id": tenant_id, "account_status": "APPROVED", "updated_at": approved_at,
        }})

    tenant_doc = await db.tenants.find_one({"id": tenant_id})
    slug = tenant_doc.get("slug", "")
    role_slug = admin_role.lower().replace("_", "-")

    # Activate tenant subscription so the plan/limits take effect immediately
    if tenant_id:
        cycle = (sub.get("billing_cycle") or "MONTHLY").upper()
        months = 12 if cycle == "YEARLY" else 1
        try:
            ends_dt = datetime.now(timezone.utc) + timedelta(days=30 * months)
        except Exception:
            ends_dt = datetime.now(timezone.utc) + timedelta(days=30)
        tenant_sub = {
            "plan_code": sub["plan_code"],
            "plan_name": plan.get("name"),
            "billing_cycle": cycle,
            "status": "ACTIVE",
            "amount": sub.get("total_price"),
            "currency": sub.get("currency", "INR"),
            "current_period_started": approved_at,
            "current_period_ends": ends_dt.isoformat(),
            "subscription_id": sub_id,
            "activated_at": approved_at,
        }
        await db.tenants.update_one({"id": tenant_id}, {"$set": {
            "subscription": tenant_sub, "status": "APPROVED", "updated_at": approved_at,
        }})

    await db.platform_subscriptions.update_one(
        {"id": sub_id},
        {"$set": {"status": "ACTIVE", "contract_pdf_path": pdf_path,
                  "approved_at": approved_at, "approved_by": user["email"], "tenant_id": tenant_id}}
    )

    # Save contract record
    contract_doc = {
        "id": str(uuid.uuid4()), "subscription_id": sub_id, "tenant_id": tenant_id,
        "plan_code": sub["plan_code"], "total_price": sub["total_price"],
        "pdf_path": pdf_path, "filename": f"contract-{sub_id}.pdf",
        "customer_email": sub["email"], "customer_company": sub["company_name"],
        "generated_at": now_iso(), "generated_by": user["email"],
    }
    await db.platform_contracts.insert_one(contract_doc)

    # ---- Welcome message: portal URL + login credentials ----
    # Portal URL follows the tenant-slug/role-slug scheme used across the app.
    from urllib.parse import urljoin as _urljoin  # local import to avoid top-level clutter
    base_url = os.environ.get("PUBLIC_BASE_URL") or ""
    portal_url = f"{base_url.rstrip('/')}/{slug}/{role_slug}" if base_url else f"/{slug}/{role_slug}"

    welcome_subject = f"Welcome to TileSphere — your {sub['company_name']} portal is ready"
    welcome_body_email = (
        f"Hi {sub.get('contact_name') or sub['company_name']},\n\n"
        f"Your TileSphere {portal.title()} subscription is now ACTIVE.\n\n"
        f"Your customized portal URL: {portal_url}\n\n"
        f"Login credentials:\n  Email:    {sub['email']}\n  Password: {dummy_password}\n\n"
        f"⚠ Please change your password after first sign-in.\n\n"
        f"Plan: {plan.get('name')}  ·  Billing: {sub.get('billing_cycle')}\n"
        f"Included roles for this portal: {len(included_roles)}\n\n"
        f"Contract PDF is attached to your account for download.\n\n"
        f"— The TileSphere team"
    )
    welcome_body_whatsapp = (
        f"Welcome to TileSphere, {sub['company_name']}! Your {portal.title()} portal is ready.\n"
        f"Portal URL: {portal_url}\n"
        f"Email: {sub['email']}\n"
        f"Temp password: {dummy_password}\n"
        f"Please change your password after sign-in."
    )
    welcome_doc = {
        "id": str(uuid.uuid4()), "subscription_id": sub_id, "tenant_id": tenant_id,
        "channels": ["email", "whatsapp"],  # what SA sees; actual delivery depends on integrations
        "email_to": sub["email"], "phone_to": sub.get("phone"),
        "portal_url": portal_url, "portal_type": portal,
        "email_subject": welcome_subject, "email_body": welcome_body_email,
        "whatsapp_body": welcome_body_whatsapp,
        "delivery_status": "QUEUED",  # MOCKED — actual send requires configured Twilio/SendGrid integrations
        "created_at": approved_at,
    }
    await db.welcome_messages.insert_one(welcome_doc)

    # In-app notification (best effort — only delivered if user exists)
    if existing_user:
        await db.notifications.insert_one({
            "id": str(uuid.uuid4()), "user_id": existing_user["id"],
            "title": "Your TileSphere subscription is active",
            "body": f"Welcome to {plan['name']}. Your portal: {portal_url}",
            "link": f"/contracts/{contract_doc['id']}/download",
            "kind": "success", "read": False, "created_at": now_iso(),
        })
    return {"ok": True, "contract_id": contract_doc["id"], "pdf_path": pdf_path,
            "portal_url": portal_url, "provisioned": provisioned,
            "welcome_message_id": welcome_doc["id"]}


@api.post("/platform/subscriptions/{sub_id}/reject")
async def admin_reject_subscription(sub_id: str, body: dict, user: dict = Depends(require_approved)):
    _require_super(user)
    sub = await db.platform_subscriptions.find_one({"id": sub_id})
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    reason = body.get("reason") or "Not approved"
    await db.platform_subscriptions.update_one(
        {"id": sub_id},
        {"$set": {"status": "REJECTED", "rejected_at": now_iso(),
                  "rejected_by": user["email"], "rejection_reason": reason}}
    )
    return {"ok": True}


@api.get("/contracts/{contract_id}/download")
async def download_contract(contract_id: str, user: dict = Depends(get_current_user)):
    c = await db.platform_contracts.find_one({"id": contract_id})
    if not c:
        raise HTTPException(status_code=404, detail="Contract not found")
    # Authz: super admin OR matching customer email OR same tenant
    if user.get("role") != "SUPER_ADMIN" and user.get("email") != c.get("customer_email") and user.get("tenant_id") != c.get("tenant_id"):
        raise HTTPException(status_code=403, detail="Not allowed to download")
    from fastapi.responses import FileResponse
    if not c.get("pdf_path") or not os.path.exists(c["pdf_path"]):
        raise HTTPException(status_code=404, detail="Contract PDF missing on disk")
    return FileResponse(c["pdf_path"], media_type="application/pdf", filename=c.get("filename", f"contract-{contract_id}.pdf"))


@api.get("/platform/public/subscriptions/{sub_id}")
async def public_subscription_status(sub_id: str):
    """Public endpoint to poll subscription state after Stripe redirect (no auth — but exposes only minimal info)."""
    sub = await db.platform_subscriptions.find_one({"id": sub_id})
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    contract = None
    if sub.get("status") == "ACTIVE":
        c = await db.platform_contracts.find_one({"subscription_id": sub_id})
        if c:
            contract = {"id": c["id"], "filename": c.get("filename")}
    return {
        "id": sub["id"], "status": sub["status"], "plan_code": sub["plan_code"],
        "billing_cycle": sub["billing_cycle"], "total_price": sub["total_price"],
        "company_name": sub["company_name"], "portal": sub["portal"],
        "contract": contract,
    }


# ---------- Pricing calculator (server-side authoritative) ----------
class PriceQuoteReq(BaseModel):
    plan_code: str
    billing_cycle: Literal["MONTHLY", "YEARLY"] = "MONTHLY"
    role_counts: dict  # {role_code: count}
    addons: Optional[dict] = None


@api.post("/platform/public/quote")
async def price_quote(body: PriceQuoteReq):
    plan = await db.platform_plans.find_one({"code": body.plan_code, "active": True})
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    cfg = await db.platform_config.find_one({"key": "pricing"})
    pricing = (cfg or {}).get("value", DEFAULT_PRICING_CONFIG)
    roles = {r["code"]: r async for r in db.platform_roles.find({"active": True})}

    base = plan["base_price_monthly"] if body.billing_cycle == "MONTHLY" else plan["base_price_yearly"]
    roles_cost = 0
    breakdown = [{"label": f"{plan['name']} base", "amount": base}]
    for code, count in (body.role_counts or {}).items():
        if not count:
            continue
        r = roles.get(code)
        if not r:
            continue
        cost = (r.get("base_cost_per_user") or 0) * count
        if body.billing_cycle == "YEARLY":
            cost = cost * 12
        if cost > 0:
            roles_cost += cost
            breakdown.append({"label": f"{r['name']} × {count}", "amount": cost})

    addons = body.addons or {}
    addons_cost = 0
    if addons.get("storage_extra_gb"):
        c = addons["storage_extra_gb"] * pricing["storage_per_extra_gb"] * (12 if body.billing_cycle == "YEARLY" else 1)
        addons_cost += c
        breakdown.append({"label": f"Extra storage · {addons['storage_extra_gb']} GB", "amount": c})
    if addons.get("integrations"):
        c = addons["integrations"] * pricing["integration_price"] * (12 if body.billing_cycle == "YEARLY" else 1)
        addons_cost += c
        breakdown.append({"label": f"Integrations · {addons['integrations']}", "amount": c})
    if addons.get("marketplace"):
        c = pricing["marketplace_addon"] * (12 if body.billing_cycle == "YEARLY" else 1)
        addons_cost += c
        breakdown.append({"label": "Marketplace add-on", "amount": c})

    subtotal = base + roles_cost + addons_cost
    discount = 0
    if body.billing_cycle == "YEARLY":
        discount = round(subtotal * pricing["yearly_discount_percent"] / 100, 2)
        breakdown.append({"label": f"Yearly discount ({pricing['yearly_discount_percent']}%)", "amount": -discount})
    after_discount = subtotal - discount
    tax = round(after_discount * pricing["tax_percent"] / 100, 2)
    breakdown.append({"label": f"GST {pricing['tax_percent']}%", "amount": tax})
    total = after_discount + tax

    return {
        "currency": pricing["currency"],
        "billing_cycle": body.billing_cycle,
        "subtotal": subtotal,
        "discount": discount,
        "tax": tax,
        "total": round(total, 2),
        "breakdown": breakdown,
    }


# ---------- Super Admin endpoints ----------
def _require_super(user: dict):
    if user.get("role") != "SUPER_ADMIN":
        raise HTTPException(status_code=403, detail="Super admin only")


class PlanUpsert(BaseModel):
    code: str
    name: str
    tagline: Optional[str] = ""
    base_price_monthly: float
    base_price_yearly: float
    currency: str = "INR"
    storage_gb: int = 10
    ai_credits: int = 0
    max_users_default: int = 10
    marketplace_access: bool = False
    support_level: Optional[str] = ""
    trial_days: int = 14
    features: List[str] = []
    highlight: bool = False
    active: bool = True
    sort_order: int = 99


@api.get("/platform/plans")
async def admin_list_plans(user: dict = Depends(require_approved)):
    _require_super(user)
    items = await db.platform_plans.find({}).sort("sort_order", 1).to_list(50)
    return [sanitize_doc(i) for i in items]


@api.post("/platform/plans")
async def admin_create_plan(body: PlanUpsert, user: dict = Depends(require_approved)):
    _require_super(user)
    if await db.platform_plans.find_one({"code": body.code}):
        raise HTTPException(status_code=400, detail="Plan code exists")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "created_at": now_iso()}
    await db.platform_plans.insert_one(doc)
    return sanitize_doc(doc)


@api.patch("/platform/plans/{plan_id}")
async def admin_update_plan(plan_id: str, body: dict, user: dict = Depends(require_approved)):
    _require_super(user)
    body.pop("id", None)
    body.pop("_id", None)
    body.pop("created_at", None)
    res = await db.platform_plans.update_one({"id": plan_id}, {"$set": {**body, "updated_at": now_iso()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Plan not found")
    return {"ok": True}


@api.delete("/platform/plans/{plan_id}")
async def admin_delete_plan(plan_id: str, user: dict = Depends(require_approved)):
    _require_super(user)
    res = await db.platform_plans.delete_one({"id": plan_id})
    return {"ok": res.deleted_count > 0}


class RoleUpsert(BaseModel):
    code: str
    name: str
    parent_code: Optional[str] = None
    portal: Literal["ORGANIZATION", "DISTRIBUTOR", "VENDOR", "DEALER", "ADMIN"] = "ORGANIZATION"
    icon: Optional[str] = "Users"
    max_children: int = 0
    base_cost_per_user: float = 0
    min_in_basic: int = 0
    max_in_basic: int = 0
    min_in_premium: int = 0
    max_in_premium: int = 0
    min_in_enterprise: int = 0
    max_in_enterprise: int = 0
    permissions: List[str] = []
    landing_visible: bool = True
    active: bool = True
    sort_order: int = 99


@api.get("/platform/roles")
async def admin_list_roles(user: dict = Depends(require_approved)):
    _require_super(user)
    items = await db.platform_roles.find({}).sort("sort_order", 1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/platform/roles")
async def admin_create_role(body: RoleUpsert, user: dict = Depends(require_approved)):
    _require_super(user)
    if await db.platform_roles.find_one({"code": body.code}):
        raise HTTPException(status_code=400, detail="Role code exists")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "created_at": now_iso()}
    await db.platform_roles.insert_one(doc)
    return sanitize_doc(doc)


@api.post("/platform/roles/{role_id}/clone")
async def admin_clone_role(role_id: str, user: dict = Depends(require_approved)):
    _require_super(user)
    r = await db.platform_roles.find_one({"id": role_id})
    if not r:
        raise HTTPException(status_code=404, detail="Role not found")
    r.pop("_id", None)
    new_code = f"{r['code']}_COPY_{uuid.uuid4().hex[:4].upper()}"
    new_doc = {**r, "id": str(uuid.uuid4()), "code": new_code, "name": f"{r['name']} (copy)", "created_at": now_iso()}
    await db.platform_roles.insert_one(new_doc)
    return sanitize_doc(new_doc)


@api.patch("/platform/roles/{role_id}")
async def admin_update_role(role_id: str, body: dict, user: dict = Depends(require_approved)):
    _require_super(user)
    body.pop("id", None)
    body.pop("_id", None)
    body.pop("created_at", None)
    res = await db.platform_roles.update_one({"id": role_id}, {"$set": {**body, "updated_at": now_iso()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Role not found")
    return {"ok": True}


@api.delete("/platform/roles/{role_id}")
async def admin_delete_role(role_id: str, user: dict = Depends(require_approved)):
    _require_super(user)
    # prevent delete if it has children
    role = await db.platform_roles.find_one({"id": role_id})
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    if await db.platform_roles.find_one({"parent_code": role["code"]}):
        raise HTTPException(status_code=400, detail="Cannot delete: role has children. Move them first.")
    res = await db.platform_roles.delete_one({"id": role_id})
    return {"ok": res.deleted_count > 0}


@api.get("/platform/config/pricing")
async def admin_pricing_config(user: dict = Depends(require_approved)):
    _require_super(user)
    cfg = await db.platform_config.find_one({"key": "pricing"})
    return (cfg or {}).get("value", DEFAULT_PRICING_CONFIG)


@api.put("/platform/config/pricing")
async def admin_update_pricing(body: dict, user: dict = Depends(require_approved)):
    _require_super(user)
    await db.platform_config.update_one(
        {"key": "pricing"}, {"$set": {"value": body, "updated_at": now_iso()}}, upsert=True)
    return {"ok": True}


@api.get("/platform/leads")
async def admin_list_leads(user: dict = Depends(require_approved)):
    _require_super(user)
    items = await db.platform_leads.find({}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.patch("/platform/leads/{lead_id}")
async def admin_update_lead(lead_id: str, body: dict, user: dict = Depends(require_approved)):
    _require_super(user)
    body.pop("id", None)
    body.pop("_id", None)
    body.pop("created_at", None)
    res = await db.platform_leads.update_one({"id": lead_id}, {"$set": {**body, "updated_at": now_iso()}})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Lead not found")
    return {"ok": True}


# ===========================================================================
# End TileSphere Platform Engine
# ===========================================================================


# ---------------------------------------------------------------------------
# App wiring
# ---------------------------------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# ---------------------------------------------------------------------------
# Startup: indexes & seed super admin
# ---------------------------------------------------------------------------
@app.on_event("startup")
async def startup_event():
    await db.users.create_index("email", unique=True)
    await db.users.create_index("id", unique=True)
    await db.tenants.create_index("id", unique=True)
    await db.tenants.create_index("slug", unique=True)
    await db.catalog.create_index([("tenant_id", 1)])
    await db.rfqs.create_index("id", unique=True)
    await db.orders.create_index("id", unique=True)
    await db.login_attempts.create_index("identifier", unique=True)
    await db.files.create_index([("storage_path", 1)])

    # ITER-32: One-shot backfill of legacy welcome-message URLs pointing at the internal cluster hostname.
    base = (os.environ.get("APP_PUBLIC_URL") or "").rstrip("/")
    if base:
        try:
            bad = await db.welcome_messages.count_documents({"custom_url": {"$regex": "emergentcf\\.cloud"}})
            if bad > 0:
                logger.info(f"[iter32-startup] Backfilling {bad} welcome-message URLs → {base}")
                docs = await db.welcome_messages.find({"custom_url": {"$regex": "emergentcf\\.cloud"}}).to_list(2000)
                import re as _re
                from urllib.parse import urlparse as _urlparse
                for m in docs:
                    old = m.get("custom_url") or ""
                    try: path = _urlparse(old).path
                    except Exception: path = None
                    if not path:
                        tenant = await db.tenants.find_one({"id": m.get("tenant_id")}) or {}
                        slug = tenant.get("slug")
                        if not slug: continue
                        u = await db.users.find_one({"tenant_id": m.get("tenant_id")})
                        role_slug = {"ORG_ADMIN": "org-admin", "DISTRIBUTOR": "distributor",
                                     "VENDOR_ADMIN": "vendor-admin"}.get((u or {}).get("role"), "org-admin")
                        path = f"/{slug}/{role_slug}/login"
                    new_url = f"{base}{path}"
                    body = ((m.get("channel_email") or {}).get("body") or "")
                    body = _re.sub(r"https?://[^\s]*emergentcf\.cloud[^\s]*", new_url, body)
                    upd = {"custom_url": new_url, "backfilled_at": now_iso()}
                    if body:
                        upd["channel_email.body"] = body
                        upd["channel_whatsapp.body"] = body
                    await db.welcome_messages.update_one({"id": m["id"]}, {"$set": upd})
                    if m.get("registration_id"):
                        await db.pending_registrations.update_one(
                            {"id": m["registration_id"]}, {"$set": {"custom_url": new_url}})
        except Exception as e:
            logger.error(f"[iter32-startup] Backfill skipped: {e}")

    # TileERP Phase 1 collections
    await db.audit_log.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.notifications.create_index([("user_id", 1), ("read_at", 1), ("created_at", -1)])
    await db.approval_rules.create_index([("tenant_id", 1), ("entity_type", 1)])
    await db.purchase_requisitions.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.purchase_orders.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.purchase_orders.create_index([("vendor_tenant_id", 1)])
    await db.grns.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.vendor_invoices.create_index([("tenant_id", 1), ("created_at", -1)])

    # TileERP Phase 2/4/7
    await db.items.create_index([("tenant_id", 1), ("sku", 1)], unique=True)
    await db.warehouses.create_index([("tenant_id", 1), ("code", 1)], unique=True)
    await db.stock_balances.create_index([("tenant_id", 1), ("item_id", 1), ("warehouse_id", 1), ("batch_number", 1)])
    await db.stock_movements.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.qc_inspections.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.production_orders.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.sales_invoices.create_index([("tenant_id", 1), ("customer_email", 1)])
    await db.customer_ledger.create_index([("tenant_id", 1), ("customer_email", 1), ("date", 1)])
    await db.credit_notes.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.debit_notes.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.payments.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.payment_reminders.create_index([("tenant_id", 1), ("invoice_id", 1)])
    await db.integrations.create_index([("tenant_id", 1), ("kind", 1)], unique=True)
    await db.integration_logs.create_index([("tenant_id", 1), ("created_at", -1)])

    # Warehouse Manager indexes
    await db.warehouse_bins.create_index([("tenant_id", 1), ("warehouse_id", 1), ("code", 1)], unique=True)
    await db.warehouse_grns.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.warehouse_picks.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.warehouse_packs.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.warehouse_packs.create_index([("tenant_id", 1), ("barcode", 1)])
    await db.warehouse_dispatches.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.warehouse_transfers.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.warehouse_audits.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.warehouse_equipment.create_index([("tenant_id", 1), ("code", 1)], unique=True)
    await db.warehouse_scans.create_index([("tenant_id", 1), ("at", -1)])
    await db.wh_counters.create_index([("tenant_id", 1), ("kind", 1)], unique=True)

    # Initialize object storage (non-blocking failure)
    init_storage()

    admin_email = os.environ.get("ADMIN_EMAIL", "admin@projexino.com").lower()
    admin_password = os.environ.get("ADMIN_PASSWORD", "Admin@123")
    existing = await db.users.find_one({"email": admin_email})
    if not existing:
        await db.users.insert_one(
            {
                "id": str(uuid.uuid4()),
                "email": admin_email,
                "full_name": "Projexino Super Admin",
                "password_hash": hash_password(admin_password),
                "role": "SUPER_ADMIN",
                "account_status": "APPROVED",
                "tenant_id": None,
                "created_at": now_iso(),
            }
        )
        logger.info("Seeded Super Admin: %s", admin_email)
    else:
        if not verify_password(admin_password, existing["password_hash"]):
            await db.users.update_one(
                {"email": admin_email},
                {"$set": {"password_hash": hash_password(admin_password), "account_status": "APPROVED", "role": "SUPER_ADMIN"}},
            )
            logger.info("Updated Super Admin password from env")

    # Seed demo data
    await seed_demo_data()
    await _seed_stonewave_subscription()
    # Seed platform engine (plans, roles, pricing)
    await _seed_platform_engine()


async def seed_demo_data():
    """Seed an approved demo vendor + buyer + sample catalog for showcase."""
    demo_vendor_email = "demo-vendor@ceranexus.com"
    demo_buyer_email = "demo-buyer@ceranexus.com"
    demo_password = "Demo@123"

    # Demo vendor tenant
    tenant = await db.tenants.find_one({"slug": "claymont-ceramics"})
    if not tenant:
        tenant_id = str(uuid.uuid4())
        tenant = {
            "id": tenant_id,
            "name": "Claymont Ceramics",
            "slug": "claymont-ceramics",
            "status": "APPROVED",
            "branding": {
                "company_name": "Claymont Ceramics",
                "logo_url": None,
                "primary_color": "#C85A32",
                "secondary_color": "#8F9E8B",
            },
            "address": "Plot 14, Industrial Estate, Morbi, Gujarat 363641, India",
            "tax_id": "24ABCDE1234F1Z5",
            "contact_email": demo_vendor_email,
            "contact_phone": "+91 98250 12345",
            "created_at": now_iso(),
        }
        await db.tenants.insert_one(tenant)
        logger.info("Seeded demo tenant: Claymont Ceramics")

    # Demo vendor user
    if not await db.users.find_one({"email": demo_vendor_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "email": demo_vendor_email,
            "full_name": "Riya Patel",
            "password_hash": hash_password(demo_password),
            "role": "VENDOR_ADMIN",
            "account_status": "APPROVED",
            "tenant_id": tenant["id"],
            "created_at": now_iso(),
        })
        logger.info("Seeded demo vendor: %s", demo_vendor_email)

    # Demo buyer user
    if not await db.users.find_one({"email": demo_buyer_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "email": demo_buyer_email,
            "full_name": "Arjun Mehta",
            "password_hash": hash_password(demo_password),
            "role": "BUYER",
            "account_status": "APPROVED",
            "tenant_id": None,
            "created_at": now_iso(),
        })
        logger.info("Seeded demo buyer: %s", demo_buyer_email)

    # Sample catalog for demo vendor
    if await db.catalog.count_documents({"tenant_id": tenant["id"]}) == 0:
        samples = [
            {"name": "Terracotta Heritage", "tile_size": "600x600mm", "finish": "Rustic", "batch_number": "B-2026-031", "shade_code": "TC-04", "grade": "Premium", "boxes_available": 320, "pallets_available": 16, "price_per_box": 1850, "description": "Hand-finished terracotta with rustic warmth, ideal for accent walls."},
            {"name": "Lappato Sand 60x120", "tile_size": "600x1200mm", "finish": "Lappato", "batch_number": "B-2026-018", "shade_code": "Sand-22", "grade": "Premium", "boxes_available": 540, "pallets_available": 22, "price_per_box": 2240, "description": "Large-format soft-polished tile in warm sand tone."},
            {"name": "Glossy Ivory 80x80", "tile_size": "800x800mm", "finish": "Glossy", "batch_number": "B-2025-117", "shade_code": "IV-08", "grade": "Standard", "boxes_available": 180, "pallets_available": 9, "price_per_box": 1620, "description": "Bright ivory glaze for living spaces."},
            {"name": "Matte Stoneware", "tile_size": "300x600mm", "finish": "Matte", "batch_number": "B-2026-006", "shade_code": "ST-12", "grade": "Standard", "boxes_available": 720, "pallets_available": 30, "price_per_box": 980, "description": "Slip-resistant matte for kitchens and bathrooms."},
        ]
        for s in samples:
            doc = {**s, "id": str(uuid.uuid4()), "tenant_id": tenant["id"], "created_at": now_iso()}
            await db.catalog.insert_one(doc)
        logger.info("Seeded demo catalog items")

    # ---------- Buyer-side organization (TileERP) ----------
    org_slug = "stonewave-buyers"
    buyer_org = await db.tenants.find_one({"slug": org_slug})
    if not buyer_org:
        buyer_org_id = str(uuid.uuid4())
        buyer_org = {
            "id": buyer_org_id,
            "name": "Stonewave Buyers Pvt. Ltd.",
            "slug": org_slug,
            "status": "APPROVED",
            "kind": "BUYER_ORG",
            "branding": {
                "company_name": "Stonewave Buyers",
                "logo_url": None,
                "primary_color": "#3E3A35",
                "secondary_color": "#8F9E8B",
            },
            "address": "Plot 8, Andheri East, Mumbai 400069, India",
            "tax_id": "27ABCDS5678X1Z9",
            "contact_email": "ops@stonewave.example",
            "contact_phone": "+91 98230 67890",
            "created_at": now_iso(),
        }
        await db.tenants.insert_one(buyer_org)
        logger.info("Seeded buyer org: Stonewave Buyers")

    # Org Admin
    org_admin_email = "org-admin@stonewave.example"
    if not await db.users.find_one({"email": org_admin_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "email": org_admin_email,
            "full_name": "Aanya Kapoor",
            "password_hash": hash_password(demo_password),
            "role": "ORG_ADMIN",
            "account_status": "APPROVED",
            "tenant_id": buyer_org["id"],
            "created_at": now_iso(),
        })
        logger.info("Seeded org admin: %s", org_admin_email)

    # Procurement Manager
    pm_email = "procurement@stonewave.example"
    if not await db.users.find_one({"email": pm_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "email": pm_email,
            "full_name": "Vikram Shah",
            "password_hash": hash_password(demo_password),
            "role": "PROCUREMENT_MANAGER",
            "account_status": "APPROVED",
            "tenant_id": buyer_org["id"],
            "created_at": now_iso(),
        })
        logger.info("Seeded procurement manager: %s", pm_email)

    # Default approval rules for buyer org
    if await db.approval_rules.count_documents({"tenant_id": buyer_org["id"]}) == 0:
        default_rules = [
            {"name": "PR ≤ ₹50k — PM only", "entity_type": "purchase_requisition", "min_value": 0, "max_value": 50000,
             "levels": [{"level": 1, "approver_role": "PROCUREMENT_MANAGER"}]},
            {"name": "PR > ₹50k — PM then Org Admin", "entity_type": "purchase_requisition", "min_value": 50000.01, "max_value": 0,
             "levels": [{"level": 1, "approver_role": "PROCUREMENT_MANAGER"}, {"level": 2, "approver_role": "ORG_ADMIN"}]},
            {"name": "PO ≤ ₹100k — PM only", "entity_type": "purchase_order", "min_value": 0, "max_value": 100000,
             "levels": [{"level": 1, "approver_role": "PROCUREMENT_MANAGER"}]},
            {"name": "PO > ₹100k — PM then Org Admin", "entity_type": "purchase_order", "min_value": 100000.01, "max_value": 0,
             "levels": [{"level": 1, "approver_role": "PROCUREMENT_MANAGER"}, {"level": 2, "approver_role": "ORG_ADMIN"}]},
            {"name": "Vendor invoice ≤ ₹100k — PM only", "entity_type": "vendor_invoice", "min_value": 0, "max_value": 100000,
             "levels": [{"level": 1, "approver_role": "PROCUREMENT_MANAGER"}]},
            {"name": "Vendor invoice > ₹100k — PM then Org Admin", "entity_type": "vendor_invoice", "min_value": 100000.01, "max_value": 0,
             "levels": [{"level": 1, "approver_role": "PROCUREMENT_MANAGER"}, {"level": 2, "approver_role": "ORG_ADMIN"}]},
        ]
        for r in default_rules:
            await db.approval_rules.insert_one({
                **r,
                "id": str(uuid.uuid4()),
                "tenant_id": buyer_org["id"],
                "active": True,
                "created_at": now_iso(),
            })
        logger.info("Seeded default approval rules for Stonewave Buyers")

    # ---------- Phase 2 demo: items, warehouses for Stonewave Buyers ----------
    if await db.items.count_documents({"tenant_id": buyer_org["id"]}) == 0:
        items = [
            {"sku": "RAW-CLAY-A", "name": "Premium ball clay", "item_type": "RAW", "unit": "ton", "reorder_level": 5, "standard_cost": 8500},
            {"sku": "RAW-FELDSPAR", "name": "Feldspar K10", "item_type": "RAW", "unit": "ton", "reorder_level": 3, "standard_cost": 6200},
            {"sku": "PKG-BOX-60", "name": "Cardboard tile box 60x60", "item_type": "PACKING", "unit": "box", "reorder_level": 500, "standard_cost": 45},
            {"sku": "FG-TILE-6060-M", "name": "Matte tile 600x600", "item_type": "FINISHED", "unit": "box", "reorder_level": 50, "standard_cost": 1450},
        ]
        for it in items:
            doc = {**it, "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"], "created_at": now_iso()}
            await db.items.insert_one(doc)
        logger.info("Seeded demo items for Stonewave Buyers")

    if await db.warehouses.count_documents({"tenant_id": buyer_org["id"]}) == 0:
        whs = [
            {"code": "MAIN", "name": "Main warehouse — Morbi", "address": "Plot 8 Morbi GIDC", "is_default": True},
            {"code": "TRN", "name": "Transit yard — Mumbai", "address": "JNPT yard", "is_default": False},
        ]
        for w in whs:
            doc = {**w, "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"], "created_at": now_iso()}
            await db.warehouses.insert_one(doc)
        logger.info("Seeded demo warehouses for Stonewave Buyers")

    # ---------- Super-admin demo seeds ----------
    if await db.subscription_plans.count_documents({}) == 0:
        plans = [
            {"name": "Starter", "code": "starter", "monthly_price": 4999, "yearly_price": 49990,
              "trial_days": 14, "max_users": 10, "features": ["Procurement","Inventory","Audit log"], "active": True},
            {"name": "Growth", "code": "growth", "monthly_price": 14999, "yearly_price": 149990,
              "trial_days": 14, "max_users": 50, "features": ["Everything in Starter","Finance","QC","Manufacturing","Approval delegation"], "active": True},
            {"name": "Enterprise", "code": "enterprise", "monthly_price": 49999, "yearly_price": 499990,
              "trial_days": 30, "max_users": 0, "features": ["Everything in Growth","SSO","Tally + SAP","AI assistants","Priority support"], "active": True},
        ]
        for p in plans:
            await db.subscription_plans.insert_one({**p, "id": str(uuid.uuid4()), "currency": "INR", "max_orders": 0, "created_at": now_iso()})
        logger.info("Seeded default subscription plans")

    # Platform masters — tile sizes
    if await db.master_sizes.count_documents({}) == 0:
        for n, length, width in [("300x300", 300, 300), ("600x600", 600, 600), ("600x1200", 600, 1200), ("800x1600", 800, 1600)]:
            await db.master_sizes.insert_one({"id": str(uuid.uuid4()), "kind": "sizes", "name": n,
                                                "code": n.replace("x", "x"), "meta": {"length_mm": length, "width_mm": width},
                                                "active": True, "created_at": now_iso()})
    if await db.master_finishes.count_documents({}) == 0:
        for n in ["Matte", "Glossy", "Polished", "Lappato", "Rustic"]:
            await db.master_finishes.insert_one({"id": str(uuid.uuid4()), "kind": "finishes", "name": n, "active": True, "created_at": now_iso()})
    if await db.master_units.count_documents({}) == 0:
        for n in ["box", "sqft", "sqm", "piece", "ton", "kg"]:
            await db.master_units.insert_one({"id": str(uuid.uuid4()), "kind": "units", "name": n, "active": True, "created_at": now_iso()})
    if await db.marketplace_categories.count_documents({}) == 0:
        for n in ["Floor tiles", "Wall tiles", "Outdoor tiles", "Decorative tiles"]:
            await db.marketplace_categories.insert_one({"id": str(uuid.uuid4()), "kind": "categories", "name": n, "active": True, "created_at": now_iso()})

    # AI models demo
    if await db.ai_models.count_documents({}) == 0:
        for m in [
            {"name": "GPT-5.2", "provider": "openai", "model_id": "gpt-5.2", "cost_per_1k_tokens": 1.2, "enabled": True, "description": "General reasoning"},
            {"name": "Claude Sonnet 4.6", "provider": "anthropic", "model_id": "claude-sonnet-4.6", "cost_per_1k_tokens": 1.0, "enabled": True, "description": "Long-context analysis"},
            {"name": "Gemini 3 Flash", "provider": "google", "model_id": "gemini-3-flash", "cost_per_1k_tokens": 0.4, "enabled": True, "description": "Cheap + fast"},
        ]:
            await db.ai_models.insert_one({**m, "id": str(uuid.uuid4()), "created_at": now_iso()})

    # Notification templates demo
    if await db.notification_templates.count_documents({}) == 0:
        for t in [
            {"code": "approval_requested", "channel": "INAPP", "subject": None, "body": "{{actor}} requested your approval on {{entity_type}} {{entity_id}}.", "variables": ["actor","entity_type","entity_id"], "active": True},
            {"code": "invoice_overdue", "channel": "EMAIL", "subject": "Invoice {{invoice_no}} is overdue", "body": "Hi {{customer}},\n\nInvoice {{invoice_no}} for ₹{{amount}} is overdue.", "variables": ["customer","invoice_no","amount"], "active": True},
            {"code": "trial_expiry_3d", "channel": "EMAIL", "subject": "Your TileERP trial ends in 3 days", "body": "Hi {{org_name}},\n\nUpgrade now to keep your data.", "variables": ["org_name"], "active": True},
            {"code": "otp_login", "channel": "SMS", "subject": None, "body": "Your TileERP code is {{code}}. Valid 5 min.", "variables": ["code"], "active": True},
        ]:
            await db.notification_templates.insert_one({**t, "id": str(uuid.uuid4()), "created_at": now_iso()})

    # CMS demo
    if await db.cms_pages.count_documents({}) == 0:
        for p in [
            {"slug": "landing", "title": "TileERP — built for the ceramic industry", "kind": "LANDING", "content": "# Welcome to TileERP\n\nMulti-tenant ERP for tile manufacturers, dealers and buyers.", "published": True},
            {"slug": "privacy", "title": "Privacy policy", "kind": "PRIVACY", "content": "We respect your data.", "published": True},
            {"slug": "terms",   "title": "Terms of service",  "kind": "TERMS",   "content": "Use TileERP responsibly.", "published": True},
        ]:
            await db.cms_pages.insert_one({**p, "id": str(uuid.uuid4()), "created_at": now_iso(), "author": "system"})

    # ---------- Sales team demo ----------
    sales_mgr_email = "sales-manager@stonewave.example"
    sm = await db.users.find_one({"email": sales_mgr_email})
    if not sm:
        sm = {
            "id": str(uuid.uuid4()),
            "tenant_id": buyer_org["id"],
            "email": sales_mgr_email,
            "full_name": "Priya Iyer",
            "password_hash": hash_password("Demo@123"),
            "role": "SALES_MANAGER",
            "account_status": "APPROVED",
            "mfa_enabled": False,
            "created_at": now_iso(),
        }
        await db.users.insert_one(sm)
        logger.info("Seeded demo Sales Manager")

    exec_emails = [("sales-exec1@stonewave.example", "Karan Verma"), ("sales-exec2@stonewave.example", "Meera Joshi")]
    sales_execs = []
    for em, nm in exec_emails:
        existing = await db.users.find_one({"email": em})
        if not existing:
            existing = {
                "id": str(uuid.uuid4()),
                "tenant_id": buyer_org["id"], "email": em, "full_name": nm,
                "password_hash": hash_password("Demo@123"),
                "role": "SALES_EXECUTIVE",
                "account_status": "APPROVED", "mfa_enabled": False,
                "created_at": now_iso(),
            }
            await db.users.insert_one(existing)
        sales_execs.append(existing)

    # Demo customers
    if await db.customers.count_documents({"tenant_id": buyer_org["id"]}) == 0:
        cust_seed = [
            {"name": "Sunrise Builders", "kind": "BUILDER", "phone": "+91 98200 11111", "email": "purchase@sunrise.in", "credit_limit": 500000, "address": "Andheri, Mumbai"},
            {"name": "Studio Avani Architects", "kind": "ARCHITECT", "phone": "+91 98201 22222", "email": "hi@avani.studio", "credit_limit": 150000, "address": "Bandra, Mumbai"},
            {"name": "Maple Interiors", "kind": "DESIGNER", "phone": "+91 98202 33333", "email": "design@maple.in", "credit_limit": 200000, "address": "Pune"},
            {"name": "Patel Contractors", "kind": "CONTRACTOR", "phone": "+91 98203 44444", "email": "patel@build.in", "credit_limit": 300000, "address": "Surat"},
            {"name": "Mr. Rohit Mehra", "kind": "CUSTOMER", "phone": "+91 98204 55555", "email": "rohit@home.com", "credit_limit": 0, "address": "Vile Parle"},
        ]
        for c in cust_seed:
            await db.customers.insert_one({**c, "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"],
                                            "created_at": now_iso(), "created_by": sm["id"], "outstanding": 0})
        logger.info("Seeded demo customers")

    # Demo leads
    if await db.leads.count_documents({"tenant_id": buyer_org["id"]}) == 0:
        leads_seed = [
            {"name": "Anil Khanna",   "company": "Khanna Realty",     "phone": "+91 98300 11111", "stage": "NEW",          "estimated_value": 450000, "source": "website",   "assigned_to": sales_execs[0]["id"], "customer_type": "BUILDER"},
            {"name": "Geeta Sharma",  "company": "GS Designs",        "phone": "+91 98301 22222", "stage": "QUALIFIED",    "estimated_value": 180000, "source": "referral",  "assigned_to": sales_execs[0]["id"], "customer_type": "DESIGNER"},
            {"name": "Builders Edge", "company": "Builders Edge LLP", "phone": "+91 98302 33333", "stage": "PROPOSAL",     "estimated_value": 720000, "source": "exhibition","assigned_to": sales_execs[1]["id"], "customer_type": "BUILDER"},
            {"name": "Maya Patel",    "company": "Patel & Co",        "phone": "+91 98303 44444", "stage": "NEGOTIATION", "estimated_value": 380000, "source": "walk-in",   "assigned_to": sales_execs[1]["id"], "customer_type": "CONTRACTOR"},
            {"name": "Studio Lumen",  "company": "Lumen Architects",  "phone": "+91 98304 55555", "stage": "WON",         "estimated_value": 950000, "source": "referral",  "assigned_to": sales_execs[0]["id"], "customer_type": "ARCHITECT"},
        ]
        for ld in leads_seed:
            await db.leads.insert_one({**ld, "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"],
                                        "created_by": sm["id"], "created_at": now_iso(),
                                        "notes": [], "timeline": [{"at": now_iso(), "by": sm["email"], "what": "Lead created"}]})
        logger.info("Seeded demo leads")

    # Demo monthly target for current month
    current_period = datetime.now(timezone.utc).strftime("%Y-%m")
    if await db.sales_targets.count_documents({"tenant_id": buyer_org["id"], "period": current_period}) == 0:
        for exec_user, val in zip(sales_execs, [1500000, 1200000]):
            await db.sales_targets.insert_one({
                "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"],
                "user_id": exec_user["id"], "period": current_period,
                "target_value": val, "incentive_rate_pct": 2.5, "created_at": now_iso(),
            })

    # Demo dealer
    morbi_dealer = None
    seed_dealers = [
        {"name": "Morbi Tile Hub",   "code": "DLR-001", "region": "West", "phone": "+91 99000 11111", "email": "orders@morbihub.in", "pricing_tier": "GOLD", "credit_limit": 500000},
        {"name": "Pune Tile Center", "code": "DLR-002", "region": "West", "phone": "+91 99000 22222", "email": "sales@punetilecenter.in", "pricing_tier": "SILVER", "credit_limit": 250000},
    ]
    for d in seed_dealers:
        existing = await db.sales_dealers.find_one({"code": d["code"]})
        if not existing:
            doc_d = {**d, "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"],
                      "status": "ACTIVE", "outstanding": 0, "outstanding_balance": 0,
                      "assigned_executive": sales_execs[0]["id"],
                      "created_at": now_iso(), "created_by": sm["id"]}
            await db.sales_dealers.insert_one(doc_d)
            if d["code"] == "DLR-001":
                morbi_dealer = doc_d
        else:
            # Migrate: backfill missing required fields on already-seeded dealer
            await db.sales_dealers.update_one({"id": existing["id"]}, {"$set": {
                "pricing_tier": existing.get("pricing_tier") or d["pricing_tier"],
                "credit_limit": existing.get("credit_limit") or d["credit_limit"],
                "outstanding_balance": existing.get("outstanding_balance") or existing.get("outstanding") or 0,
            }})
            if d["code"] == "DLR-001":
                morbi_dealer = await db.sales_dealers.find_one({"id": existing["id"]})
    if morbi_dealer is None:
        morbi_dealer = await db.sales_dealers.find_one({"code": "DLR-001"})

    # Seed a demo Dealer user tied to Morbi Tile Hub
    dealer_email = "dealer@morbihub.example"
    if morbi_dealer and not await db.users.find_one({"email": dealer_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "tenant_id": buyer_org["id"], "dealer_id": morbi_dealer["id"],
            "email": dealer_email, "full_name": "Rakesh Patel (Morbi Tile Hub)",
            "password_hash": hash_password("Demo@123"), "role": "DEALER",
            "account_status": "APPROVED", "mfa_enabled": False, "created_at": now_iso(),
        })
        logger.info("Seeded demo Dealer user")

    # Seed a demo Distributor user
    dist_email = "distributor@stonewave.example"
    if not await db.users.find_one({"email": dist_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "tenant_id": buyer_org["id"],
            "email": dist_email, "full_name": "Sanjay Mehta (West India Distribution)",
            "password_hash": hash_password("Demo@123"), "role": "DISTRIBUTOR",
            "account_status": "APPROVED", "mfa_enabled": False, "created_at": now_iso(),
        })
        logger.info("Seeded demo Distributor user")

    # ---------- Warehouse Manager demo ----------
    wh_email = "warehouse@stonewave.example"
    if not await db.users.find_one({"email": wh_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "tenant_id": buyer_org["id"],
            "email": wh_email, "full_name": "Harish Solanki (Warehouse Manager)",
            "password_hash": hash_password("Demo@123"), "role": "WAREHOUSE_MANAGER",
            "account_status": "APPROVED", "mfa_enabled": False, "created_at": now_iso(),
        })
        logger.info("Seeded demo Warehouse Manager user")

    # ---------- Chartered Accountant (CA) demo ----------
    ca_email = "ca@stonewave.example"
    if not await db.users.find_one({"email": ca_email}):
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "tenant_id": buyer_org["id"],
            "email": ca_email, "full_name": "Sneha Iyer (Chartered Accountant)",
            "password_hash": hash_password("Demo@123"), "role": "CA",
            "account_status": "APPROVED", "mfa_enabled": False, "created_at": now_iso(),
        })
        logger.info("Seeded demo CA user")

    # ---------- Additional sub-role demo users (all @Demo@123) ----------
    subrole_users = [
        ("finance@stonewave.example",      "Ritu Malhotra",   "FINANCE_MANAGER"),
        ("inventory@stonewave.example",    "Kunal Deshmukh",  "INVENTORY_MANAGER"),
        ("production@stonewave.example",   "Vikram Rathore",  "PRODUCTION_MANAGER"),
        ("sales@stonewave.example",        "Anita Kapoor",    "SALES_MARKETING_MANAGER"),
        ("qc@stonewave.example",           "Dr. Meera Nair",  "QC_MANAGER"),
        ("dispatch@stonewave.example",     "Suresh Yadav",    "DISPATCH_MANAGER"),
        ("store@stonewave.example",        "Pankaj Verma",    "STORE_MANAGER"),
        ("hr@stonewave.example",           "Neha Bhatt",      "HR_MANAGER"),
        ("purchase-exec@stonewave.example","Amit Sharma",     "PURCHASE_EXECUTIVE"),
        ("dispatch-exec@stonewave.example","Rohit Gupta",     "DISPATCH_EXECUTIVE"),
        ("accounts-exec@stonewave.example","Priya Nair",      "ACCOUNTS_EXECUTIVE"),
    ]
    for email, full_name, role_code in subrole_users:
        if not await db.users.find_one({"email": email}):
            await db.users.insert_one({
                "id": str(uuid.uuid4()),
                "tenant_id": buyer_org["id"],
                "email": email, "full_name": f"{full_name} ({role_code.replace('_', ' ').title()})",
                "password_hash": hash_password("Demo@123"), "role": role_code,
                "account_status": "APPROVED", "mfa_enabled": False, "created_at": now_iso(),
            })
            logger.info("Seeded demo %s user", role_code)

    # Additional FG SKUs so warehouse has more variety
    extra_skus = [
        {"sku": "FG-TILE-6060-G", "name": "Glossy tile 600x600", "item_type": "FINISHED", "unit": "box", "reorder_level": 40, "standard_cost": 1550},
        {"sku": "FG-TILE-8060-P", "name": "Polished tile 800x600", "item_type": "FINISHED", "unit": "box", "reorder_level": 30, "standard_cost": 1850},
        {"sku": "FG-TILE-1212-L", "name": "Lappato tile 1200x1200", "item_type": "FINISHED", "unit": "box", "reorder_level": 25, "standard_cost": 2200},
        {"sku": "FG-TILE-3030-R", "name": "Rustic floor 300x300", "item_type": "FINISHED", "unit": "box", "reorder_level": 60, "standard_cost": 950},
        {"sku": "RAW-GLAZE-W", "name": "White glaze frit", "item_type": "RAW", "unit": "ton", "reorder_level": 2, "standard_cost": 12500},
        {"sku": "PKG-PALLET", "name": "Wooden pallet", "item_type": "PACKING", "unit": "piece", "reorder_level": 50, "standard_cost": 480},
        {"sku": "PKG-STRETCH", "name": "Stretch film roll", "item_type": "PACKING", "unit": "roll", "reorder_level": 20, "standard_cost": 360},
        {"sku": "CON-FUEL-LPG", "name": "LPG cylinder (forklift)", "item_type": "CONSUMABLE", "unit": "cylinder", "reorder_level": 6, "standard_cost": 1800},
    ]
    for sk in extra_skus:
        if not await db.items.find_one({"tenant_id": buyer_org["id"], "sku": sk["sku"]}):
            await db.items.insert_one({**sk, "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"], "created_at": now_iso()})

    # Bins for MAIN warehouse: 3 zones × 5 racks × 4 bins
    main_wh = await db.warehouses.find_one({"tenant_id": buyer_org["id"], "code": "MAIN"})
    if main_wh and await db.warehouse_bins.count_documents({"tenant_id": buyer_org["id"], "warehouse_id": main_wh["id"]}) == 0:
        for zone in ("A", "B", "C"):
            for rack in range(1, 6):
                for level in range(1, 5):
                    code = f"{zone}-R{rack:02d}-L{level}"
                    await db.warehouse_bins.insert_one({
                        "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"],
                        "warehouse_id": main_wh["id"], "warehouse_name": main_wh["name"],
                        "code": code, "zone": zone, "rack": f"R{rack:02d}", "level": f"L{level}",
                        "capacity": 100, "created_at": now_iso(),
                    })
        logger.info("Seeded 60 warehouse bins in MAIN warehouse")

    # Stock balances for items (so KPIs are non-zero)
    if main_wh:
        all_items = await db.items.find({"tenant_id": buyer_org["id"]}).to_list(100)
        import random
        random.seed(42)
        for it in all_items:
            existing = await db.stock_balances.find_one({
                "tenant_id": buyer_org["id"], "item_id": it["id"], "warehouse_id": main_wh["id"], "batch_number": None})
            if existing:
                continue
            qty = random.randint(20, 250)
            await db.stock_balances.insert_one({
                "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"],
                "item_id": it["id"], "warehouse_id": main_wh["id"],
                "batch_number": None, "quantity": qty,
                "avg_cost": it.get("standard_cost", 0), "updated_at": now_iso(),
            })

    # Equipment
    if await db.warehouse_equipment.count_documents({"tenant_id": buyer_org["id"]}) == 0:
        equipments = [
            {"code": "FL-01", "type": "FORKLIFT", "name": "Toyota 8FBE15", "assigned_to": "Operator A", "status": "ACTIVE"},
            {"code": "FL-02", "type": "FORKLIFT", "name": "Komatsu FG25T-16", "assigned_to": "Operator B", "status": "MAINTENANCE"},
            {"code": "SC-01", "type": "SCANNER", "name": "Zebra TC22 #1", "assigned_to": "Picker A", "status": "ACTIVE"},
            {"code": "SC-02", "type": "SCANNER", "name": "Zebra TC22 #2", "assigned_to": "Picker B", "status": "ACTIVE"},
            {"code": "PJ-01", "type": "PALLET_JACK", "name": "Crown WPT 3060", "assigned_to": None, "status": "ACTIVE"},
            {"code": "PJ-02", "type": "PALLET_JACK", "name": "Linde MT15", "assigned_to": None, "status": "OFFLINE"},
        ]
        for eq in equipments:
            await db.warehouse_equipment.insert_one({
                **eq, "id": str(uuid.uuid4()), "tenant_id": buyer_org["id"],
                "last_serviced": now_iso()[:10], "created_at": now_iso(),
            })
        logger.info("Seeded 6 warehouse equipment")

    # A couple of draft GRNs (so pending KPI is non-zero)
    if main_wh and await db.warehouse_grns.count_documents({"tenant_id": buyer_org["id"]}) == 0:
        items_sub = await db.items.find({"tenant_id": buyer_org["id"]}).to_list(3)
        if items_sub:
            await db.warehouse_grns.insert_one({
                "id": str(uuid.uuid4()),
                "number": f"GRN-{datetime.now(timezone.utc).year}-00001",
                "tenant_id": buyer_org["id"],
                "warehouse_id": main_wh["id"], "warehouse_name": main_wh["name"],
                "po_id": None, "vendor_name": "Gujarat Clay Suppliers",
                "received_date": now_iso(), "notes": "Inbound from vendor — pending QC",
                "lines": [{"item_id": it["id"], "item_name": it["name"], "item_sku": it["sku"],
                            "qty_received": 50, "unit_cost": it.get("standard_cost", 0),
                            "batch_number": "B-2026-01", "bin_id": None, "qc_status": "PENDING"} for it in items_sub[:2]],
                "status": "DRAFT", "created_by": "system", "created_at": now_iso(),
            })
            # Seed counter so next GRN is 00002
            await db.wh_counters.update_one(
                {"tenant_id": buyer_org["id"], "kind": "GRN"},
                {"$set": {"seq": 1}}, upsert=True)
            logger.info("Seeded sample DRAFT GRN")


@app.on_event("shutdown")
async def shutdown_event():
    client.close()


# ===========================================================================
# Org Admin · Plan-driven role/quota management + Subscription gating
# ===========================================================================

ORG_PORTAL_ROLES = (
    "ORG_ADMIN", "SALES_MARKETING_MANAGER", "SALES_EXECUTIVE", "SALES_MANAGER",
    "PROCUREMENT_MANAGER", "INVENTORY_MANAGER", "FINANCE_MANAGER",
    "PRODUCTION_MANAGER", "LAB", "QC_QA",
    "WAREHOUSE_MANAGER", "WAREHOUSE_EXECUTIVE",
    "STORE_MANAGER", "STORE_EXECUTIVE",
    "PURCHASE_MANAGER", "PURCHASE_EXECUTIVE",
    "FINANCE_EXECUTIVE", "DISPATCH_MANAGER", "DISPATCH_EXECUTIVE",
    "SALES_COORDINATOR",
)


def _compute_sub_status(sub: dict) -> dict:
    """Returns dict with status/days_remaining derived from tenant.subscription block."""
    if not sub:
        return {"status": "NONE", "days_remaining": 0, "current_period_ends": None}
    ends_iso = sub.get("current_period_ends")
    if not ends_iso:
        return {"status": sub.get("status", "ACTIVE"), "days_remaining": 9999, "current_period_ends": None}
    try:
        ends_dt = datetime.fromisoformat(ends_iso.replace("Z", "+00:00"))
    except Exception:
        return {"status": sub.get("status", "ACTIVE"), "days_remaining": 9999, "current_period_ends": ends_iso}
    now_dt = datetime.now(timezone.utc)
    delta = (ends_dt - now_dt).days
    status = sub.get("status", "ACTIVE")
    if status not in ("CANCELLED", "REJECTED") and delta < 0:
        status = "EXPIRED"
    return {"status": status, "days_remaining": max(delta, 0), "current_period_ends": ends_iso}


async def _build_effective_plan(tenant_id: str) -> dict:
    """Returns effective plan info for a tenant from platform_plans + roles."""
    tenant = await db.tenants.find_one({"id": tenant_id})
    sub = (tenant or {}).get("subscription") or {}
    sub_meta = _compute_sub_status(sub)
    plan_code = (sub.get("plan_code") or "").upper() or None
    plan_doc = None
    if plan_code:
        plan_doc = await db.platform_plans.find_one({"code": plan_code})
        if not plan_doc:
            # fallback: try lowercase legacy
            plan_doc = await db.subscription_plans.find_one({"code": plan_code.lower()})
    # roles enabled by this plan (max_in_<plan>) > 0
    plan_key = (plan_code or "").lower()  # basic / premium / enterprise
    # Trials advertise "All Premium modules" — resolve them to enterprise-tier
    # role/module access so the sidebar isn't crippled to just governance links.
    if (plan_doc and plan_doc.get("is_trial")) or plan_key.startswith("trial"):
        plan_key = "enterprise"
    max_field = f"max_in_{plan_key}" if plan_key in ("basic", "premium", "enterprise") else None
    enabled_role_docs: list = []
    if max_field:
        roles = await db.platform_roles.find({"active": True, "portal": "ORGANIZATION"}).sort("sort_order", 1).to_list(200)
        for r in roles:
            cap = int(r.get(max_field) or 0)
            if cap <= 0:
                continue
            used = await db.users.count_documents({"tenant_id": tenant_id, "role": r["code"]})
            enabled_role_docs.append({
                "code": r["code"], "name": r["name"], "parent_code": r.get("parent_code"),
                "portal": r.get("portal"), "icon": r.get("icon"),
                "max": cap, "used": used, "min": int(r.get(f"min_in_{plan_key}") or 0),
            })

    # module map — derive from enabled role codes
    enabled_codes = {r["code"] for r in enabled_role_docs}
    enabled_modules = set()
    if "ORG_ADMIN" in enabled_codes:
        enabled_modules.add("admin")
    if {"PURCHASE_MANAGER", "PURCHASE_EXECUTIVE", "PROCUREMENT_MANAGER"} & enabled_codes:
        enabled_modules.add("purchase")
    if {"STORE_MANAGER", "STORE_EXECUTIVE", "INVENTORY_MANAGER"} & enabled_codes:
        enabled_modules.add("store")
    if {"WAREHOUSE_MANAGER", "WAREHOUSE_EXECUTIVE"} & enabled_codes:
        enabled_modules.add("warehouse")
    if {"PRODUCTION_MANAGER", "LAB", "QC_QA", "G_LINE", "G_PREPARATION", "POLISHING", "DESIGN", "KILN"} & enabled_codes:
        enabled_modules.add("production")
        enabled_modules.add("qc")
    if {"FINANCE_MANAGER", "FINANCE_EXECUTIVE"} & enabled_codes:
        enabled_modules.add("finance")
    if {"SALES_MARKETING_MANAGER", "SALES_EXECUTIVE", "SALES_MANAGER", "SALES_COORDINATOR"} & enabled_codes:
        enabled_modules.add("sales")
    if {"DISPATCH_MANAGER", "DISPATCH_EXECUTIVE"} & enabled_codes:
        enabled_modules.add("dispatch")
    # always include items & audit
    enabled_modules.add("items")
    enabled_modules.add("audit")

    return {
        "tenant_id": tenant_id,
        "tenant_name": (tenant or {}).get("name"),
        "plan_code": plan_code,
        "plan_name": (plan_doc or {}).get("name") or sub.get("plan_name"),
        "plan_tagline": (plan_doc or {}).get("tagline"),
        "billing_cycle": sub.get("billing_cycle"),
        "status": sub_meta["status"],
        "current_period_ends": sub_meta["current_period_ends"],
        "days_remaining": sub_meta["days_remaining"],
        "enabled_roles": enabled_role_docs,
        "enabled_modules": sorted(enabled_modules),
        "upgrade_url": "/portals/organization#subscription-builder",
    }


@api.get("/org/effective-plan")
async def org_effective_plan(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    if user["role"] not in ORG_PORTAL_ROLES:
        # vendor / dealer / distributor: return minimal allow-all
        return {"tenant_id": user["tenant_id"], "plan_code": None, "status": "ACTIVE",
                "enabled_modules": [], "enabled_roles": [], "days_remaining": 9999,
                "upgrade_url": "/portals/organization"}
    return await _build_effective_plan(user["tenant_id"])


# ---------- Org Users CRUD with plan-quota enforcement ----------
class OrgUserCreate(BaseModel):
    email: str
    full_name: str
    role: str
    password: str = "Demo@123"


@api.post("/org/users")
async def org_create_user(body: OrgUserCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Org admin only")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    if body.role not in ORG_PORTAL_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid org role: {body.role}")
    plan = await _build_effective_plan(user["tenant_id"])
    if plan["status"] in ("EXPIRED", "NONE", "CANCELLED", "REJECTED"):
        raise HTTPException(status_code=402, detail={"code": "SUBSCRIPTION_INACTIVE",
                                                     "message": f"Subscription is {plan['status']}. Renew to add users.",
                                                     "upgrade_url": plan["upgrade_url"]})
    role_meta = next((r for r in plan["enabled_roles"] if r["code"] == body.role), None)
    if not role_meta:
        raise HTTPException(status_code=402, detail={"code": "PLAN_ROLE_NOT_INCLUDED",
                                                     "message": f"Role {body.role} is not included in {plan['plan_code']}. Upgrade to add it.",
                                                     "upgrade_url": plan["upgrade_url"]})
    if role_meta["used"] >= role_meta["max"]:
        raise HTTPException(status_code=402, detail={"code": "PLAN_LIMIT",
                                                     "message": f"Headcount limit reached for {role_meta['name']} ({role_meta['used']}/{role_meta['max']}). Upgrade your plan to add more.",
                                                     "upgrade_url": plan["upgrade_url"],
                                                     "role": body.role, "used": role_meta["used"], "max": role_meta["max"]})
    if await db.users.find_one({"email": body.email.lower()}):
        raise HTTPException(status_code=400, detail="Email already exists")
    # Fetch tenant slug so the new user's login lands on the right /<slug>/<role>/... URL.
    parent_tenant = await db.tenants.find_one({"id": user["tenant_id"]}, {"slug": 1})
    doc = {
        "id": str(uuid.uuid4()),
        "email": body.email.lower(),
        "full_name": body.full_name,
        "password_hash": hash_password(body.password),
        "role": body.role,
        "account_status": "APPROVED",
        "tenant_id": user["tenant_id"],
        "tenant_slug": (parent_tenant or {}).get("slug") or user.get("tenant_slug"),
        "must_change_password": True,
        "created_at": now_iso(),
        "created_by": user["email"],
    }
    await db.users.insert_one(doc)
    await log_audit(user, "org.user.create", "user", doc["id"], new={"email": doc["email"], "role": doc["role"]}, request=request)
    return {"id": doc["id"], "email": doc["email"], "full_name": doc["full_name"], "role": doc["role"],
            "account_status": doc["account_status"], "created_at": doc["created_at"]}


@api.delete("/org/users/{user_id}")
async def org_delete_user(user_id: str, request: Request, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Org admin only")
    target = await db.users.find_one({"id": user_id, "tenant_id": user.get("tenant_id")})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target["id"] == user["id"]:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")
    if target["role"] == "ORG_ADMIN":
        raise HTTPException(status_code=400, detail="Cannot delete another Org Admin via this endpoint")
    await db.users.delete_one({"id": user_id})
    await log_audit(user, "org.user.delete", "user", user_id, prev={"email": target["email"], "role": target["role"]}, request=request)
    return {"ok": True}


# ---------- Items: PATCH for price + vendor + extended create ----------
class ItemPatch(BaseModel):
    name: Optional[str] = None
    standard_cost: Optional[float] = None
    sale_price: Optional[float] = None
    reorder_level: Optional[float] = None
    vendor_id: Optional[str] = None
    vendor_name: Optional[str] = None
    hsn_code: Optional[str] = None
    item_type: Optional[str] = None
    unit: Optional[str] = None


@api.patch("/inventory/items/{item_id}")
async def patch_item(item_id: str, body: ItemPatch, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("INVENTORY_MANAGER", "ORG_ADMIN", "PROCUREMENT_MANAGER", "PURCHASE_MANAGER", "STORE_MANAGER"):
        raise HTTPException(status_code=403, detail="Inventory role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    item = await db.items.find_one({"id": item_id, "tenant_id": user["tenant_id"]})
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    update = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    update["updated_at"] = now_iso()
    await db.items.update_one({"id": item_id}, {"$set": update})
    await log_audit(user, "item.update", "item", item_id, prev=sanitize_doc(item), new=update, request=request)
    return sanitize_doc(await db.items.find_one({"id": item_id}))


# ---------- Sales orders feeding production (for Production page tracker) ----------
@api.get("/manufacturing/sales-orders-queue")
async def production_sales_queue(user: dict = Depends(require_approved)):
    if user["role"] not in ("PRODUCTION_MANAGER", "ORG_ADMIN", "SALES_MANAGER", "SALES_MARKETING_MANAGER", "ORG_ADMIN"):
        raise HTTPException(status_code=403, detail="Production/Sales role required")
    if not user.get("tenant_id"):
        return []
    # Collect any sales orders from sales_orders or orders collection
    q = {"tenant_id": user["tenant_id"]}
    out = []
    async for o in db.sales_orders.find(q).sort("created_at", -1).limit(100):
        out.append({
            "id": o["id"], "number": o.get("number"), "customer_name": o.get("customer_name"),
            "product_name": o.get("product_name"), "product_code": o.get("product_code"),
            "salesperson_name": o.get("salesperson_name"),
            "total_qty": sum((li.get("quantity") or 0) for li in (o.get("lines") or [])) or o.get("total_qty") or 0,
            "status": o.get("status", "OPEN"), "production_status": o.get("production_status", "QUEUED"),
            "target_date": o.get("delivery_date") or o.get("target_date"),
            "amount": o.get("total") or o.get("amount") or 0,
            "created_at": o.get("created_at"),
        })
    # Also include orders collection
    async for o in db.orders.find(q).sort("created_at", -1).limit(50):
        if not any(x["id"] == o["id"] for x in out):
            out.append({
                "id": o["id"], "number": o.get("number") or o["id"][:8],
                "customer_name": o.get("buyer_name") or o.get("customer_name") or "—",
                "total_qty": o.get("quantity") or 0,
                "status": o.get("status", "OPEN"), "production_status": o.get("production_status", "QUEUED"),
                "target_date": o.get("target_date") or o.get("delivery_date"),
                "amount": o.get("total") or 0, "created_at": o.get("created_at"),
            })
    return out


# ---------- Quick sales order create (from Production queue / Org Admin) ----------
class QuickSalesOrder(BaseModel):
    customer_name: str
    salesperson_name: Optional[str] = None
    product_id: Optional[str] = None
    product_code: Optional[str] = None
    product_name: str
    quantity: float
    unit: str = "box"
    unit_price: float = 0
    target_date: Optional[str] = None
    notes: Optional[str] = None


@api.post("/manufacturing/sales-orders")
async def create_quick_sales_order(body: QuickSalesOrder, request: Request, user: dict = Depends(require_approved)):
    """Create a sales order directly from the Production Sales-Orders queue.
    Used by Org Admin / Production Manager when Sales team hasn't yet raised a formal order."""
    if user["role"] not in ("PRODUCTION_MANAGER", "ORG_ADMIN", "SALES_MANAGER", "SALES_MARKETING_MANAGER"):
        raise HTTPException(status_code=403, detail="Production/Sales role required")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    if body.quantity <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be positive")

    ono = f"SO-{datetime.now().strftime('%Y%m')}-{uuid.uuid4().hex[:4].upper()}"
    amount = float(body.unit_price or 0) * float(body.quantity)
    line = {
        "item_id": body.product_id or "",
        "item_name": body.product_name,
        "product_code": body.product_code or "",
        "quantity": float(body.quantity),
        "unit": body.unit or "box",
        "unit_price": float(body.unit_price or 0),
        "subtotal": amount,
    }
    doc = {
        "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], "number": ono,
        "customer_name": body.customer_name,
        "salesperson_name": body.salesperson_name or user.get("full_name") or user["email"],
        "product_id": body.product_id, "product_code": body.product_code, "product_name": body.product_name,
        "lines": [line], "total": amount, "total_qty": float(body.quantity),
        "delivery_date": body.target_date, "notes": body.notes,
        "status": "PENDING", "production_status": "QUEUED",
        "created_by": user["id"], "created_by_email": user["email"],
        "created_at": now_iso(),
    }
    await db.sales_orders.insert_one(doc)
    await log_audit(user, "sales_order.quick_create", "sales_order", doc["id"], new=doc, request=request)
    return sanitize_doc(doc)


# ---------- Org-wide CA audit overview (read-only aggregation) ----------
@api.get("/org/audit-overview")
async def org_audit_overview(user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "CA"):
        raise HTTPException(status_code=403, detail="Org admin or CA only")
    tid = user.get("tenant_id")
    if not tid:
        raise HTTPException(status_code=400, detail="Tenant required")

    async def _count(col_name, q=None):
        col = getattr(db, col_name)
        return await col.count_documents({"tenant_id": tid, **(q or {})})

    inv_total_cur = db.sales_invoices.aggregate([
        {"$match": {"tenant_id": tid}},
        {"$group": {"_id": None, "total": {"$sum": "$total"}, "outstanding": {"$sum": "$outstanding"}}},
    ])
    inv_summary = {"total": 0, "outstanding": 0}
    async for r in inv_total_cur:
        inv_summary = {"total": r.get("total") or 0, "outstanding": r.get("outstanding") or 0}

    po_total_cur = db.purchase_orders.aggregate([
        {"$match": {"tenant_id": tid}},
        {"$group": {"_id": None, "total": {"$sum": "$total"}}},
    ])
    po_summary = 0
    async for r in po_total_cur:
        po_summary = r.get("total") or 0

    stock_cur = db.stock_balances.aggregate([
        {"$match": {"tenant_id": tid}},
        {"$group": {"_id": None, "value": {"$sum": {"$multiply": ["$quantity", {"$ifNull": ["$avg_cost", 0]}]}}}},
    ])
    stock_value = 0
    async for r in stock_cur:
        stock_value = r.get("value") or 0

    counts = {
        "users": await _count("users"),
        "items": await _count("items"),
        "warehouses": await _count("warehouses"),
        "purchase_orders": await _count("purchase_orders"),
        "requisitions": await _count("purchase_requisitions"),
        "grns": await _count("grns"),
        "sales_invoices": await _count("sales_invoices"),
        "payments": await _count("payments"),
        "credit_notes": await _count("credit_notes"),
        "production_orders": await _count("production_orders"),
        "qc_inspections": await _count("qc_inspections"),
        "audit_events": await _count("audit_events"),
    }

    recent_audit = []
    async for ev in db.audit_events.find({"tenant_id": tid}).sort("created_at", -1).limit(20):
        recent_audit.append({"id": ev.get("id"), "action": ev.get("action"),
                              "entity_type": ev.get("entity_type"), "entity_id": ev.get("entity_id"),
                              "actor": ev.get("actor_email"), "created_at": ev.get("created_at")})

    return {
        "counts": counts,
        "financial": {
            "ar_total": inv_summary["total"], "ar_outstanding": inv_summary["outstanding"],
            "ap_open_po": po_summary, "stock_value": stock_value,
        },
        "recent_audit": recent_audit,
        "generated_at": now_iso(),
    }


# ---------- CA audit notes (created by CA role, visible to Org Admin) ----------
class CAAuditNote(BaseModel):
    title: str
    category: Optional[str] = None  # e.g. GST, TDS, Compliance, Suggestion
    severity: Literal["INFO", "OBSERVATION", "WARNING", "CRITICAL"] = "OBSERVATION"
    body: str
    period: Optional[str] = None  # e.g. FY 2025-26, Q1
    attachments: Optional[List[str]] = None


@api.get("/org/audit-notes")
async def list_ca_audit_notes(user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "CA", "FINANCE_MANAGER"):
        raise HTTPException(status_code=403, detail="Not allowed")
    tid = user.get("tenant_id")
    if not tid:
        return []
    items = await db.ca_audit_notes.find({"tenant_id": tid}).sort("created_at", -1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/org/audit-notes")
async def create_ca_audit_note(body: CAAuditNote, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("CA", "ORG_ADMIN"):
        raise HTTPException(status_code=403, detail="CA or Org Admin only")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()),
           "tenant_id": user["tenant_id"],
           "number": f"CA-{datetime.now(timezone.utc).strftime('%y%m%d')}-{uuid.uuid4().hex[:4].upper()}",
           "created_by": user["email"], "created_by_role": user["role"],
           "status": "OPEN", "created_at": now_iso()}
    await db.ca_audit_notes.insert_one(doc)
    await log_audit(user, "ca_audit_note.create", "ca_audit_note", doc["id"], new=doc, request=request)
    # Notify Org Admin(s) of tenant
    if user["role"] == "CA":
        async for admin in db.users.find({"tenant_id": user["tenant_id"], "role": "ORG_ADMIN"}):
            await db.notifications.insert_one({
                "id": str(uuid.uuid4()), "user_id": admin["id"],
                "title": f"New CA note: {body.title}",
                "body": body.body[:200],
                "link": "/org/audit-ca",
                "kind": "info", "read": False, "created_at": now_iso(),
            })
    return sanitize_doc(doc)


@api.patch("/org/audit-notes/{note_id}")
async def update_ca_audit_note(note_id: str, body: dict, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "CA"):
        raise HTTPException(status_code=403, detail="Not allowed")
    allowed = {k: v for k, v in body.items() if k in ("status", "resolution_note")}
    if not allowed:
        raise HTTPException(status_code=400, detail="Nothing to update")
    allowed["updated_at"] = now_iso()
    res = await db.ca_audit_notes.update_one({"id": note_id, "tenant_id": user["tenant_id"]}, {"$set": allowed})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Note not found")
    await log_audit(user, "ca_audit_note.update", "ca_audit_note", note_id, new=allowed, request=request)
    return sanitize_doc(await db.ca_audit_notes.find_one({"id": note_id}))


# ---------- Seed Stonewave with ENTERPRISE plan-subscription block ----------
async def _seed_stonewave_subscription():
    """Ensure the demo Stonewave Buyers tenant has an active ENTERPRISE plan attached
    so every demo seat is unlocked. Idempotent."""
    tenant = await db.tenants.find_one({"slug": "stonewave-buyers"})
    if not tenant:
        return
    existing = (tenant.get("subscription") or {})
    if existing.get("plan_code") == "ENTERPRISE" and existing.get("status") == "ACTIVE":
        return
    now = datetime.now(timezone.utc)
    sub = {
        "tenant_id": tenant["id"],
        "plan_code": "ENTERPRISE",
        "plan_name": "Enterprise",
        "billing_cycle": "YEARLY",
        "amount": 149990,
        "currency": "INR",
        "status": "ACTIVE",
        "started_at": now.isoformat(),
        "current_period_ends": (now + timedelta(days=365)).isoformat(),
        "auto_renew": True,
    }
    await db.tenants.update_one({"id": tenant["id"]}, {"$set": {"subscription": sub, "updated_at": now_iso()}})
    logger.info("Stonewave attached to ENTERPRISE plan")


# ===========================================================================
# Org Admin · KPIs, Vendors, Profile, Dispatch, Audit details, Inspection uploads
# ===========================================================================

def _month_bounds():
    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat()


@api.get("/org/dashboard-kpis")
async def org_dashboard_kpis(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    tid = user["tenant_id"]
    month_start = _month_bounds()

    # Dispatch this month (SQM + INR)
    disp_cur = db.warehouse_dispatches.aggregate([
        {"$match": {"tenant_id": tid, "created_at": {"$gte": month_start}}},
        {"$group": {"_id": None,
                     "total_sqm": {"$sum": {"$ifNull": ["$total_sqm", 0]}},
                     "total_value": {"$sum": {"$ifNull": ["$total_value", 0]}},
                     "count": {"$sum": 1}}}
    ])
    dispatch_month = {"sqm": 0, "value": 0, "count": 0}
    async for r in disp_cur:
        dispatch_month = {"sqm": r.get("total_sqm") or 0, "value": r.get("total_value") or 0, "count": r.get("count") or 0}

    # also count from /org/dispatches custom collection
    od_cur = db.org_dispatches.aggregate([
        {"$match": {"tenant_id": tid, "created_at": {"$gte": month_start}}},
        {"$group": {"_id": None,
                     "sqm": {"$sum": {"$ifNull": ["$total_sqm", 0]}},
                     "value": {"$sum": {"$ifNull": ["$total_value", 0]}},
                     "count": {"$sum": 1}}}
    ])
    async for r in od_cur:
        dispatch_month["sqm"] += r.get("sqm") or 0
        dispatch_month["value"] += r.get("value") or 0
        dispatch_month["count"] += r.get("count") or 0

    # Payments received this month
    pay_cur = db.payments.aggregate([
        {"$match": {"tenant_id": tid, "date": {"$gte": month_start}}},
        {"$group": {"_id": None, "total": {"$sum": "$amount"}, "count": {"$sum": 1}}}
    ])
    payments_month = {"total": 0, "count": 0}
    async for r in pay_cur:
        payments_month = {"total": r.get("total") or 0, "count": r.get("count") or 0}

    # AR outstanding
    ar_cur = db.sales_invoices.aggregate([
        {"$match": {"tenant_id": tid}},
        {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$outstanding", 0]}}}}
    ])
    ar_outstanding = 0
    async for r in ar_cur:
        ar_outstanding = r.get("total") or 0

    # AP outstanding (vendor invoices)
    ap_cur = db.vendor_invoices.aggregate([
        {"$match": {"tenant_id": tid}},
        {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$outstanding", "$total"]}}}}
    ])
    ap_outstanding = 0
    async for r in ap_cur:
        ap_outstanding = r.get("total") or 0

    return {
        "dispatch_month": dispatch_month,
        "payments_month": payments_month,
        "ar_outstanding": ar_outstanding,
        "ap_outstanding": ap_outstanding,
        "month_start": month_start,
    }


# ---------- Org vendors (internal vendor master, distinct from marketplace) ----------
class OrgVendorCreate(BaseModel):
    name: str
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    address: Optional[str] = None
    gstin: Optional[str] = None
    pan: Optional[str] = None
    category: Optional[str] = None
    notes: Optional[str] = None
    gst_certificate_url: Optional[str] = None
    pan_card_url: Optional[str] = None
    incorporation_certificate_url: Optional[str] = None


@api.get("/org/vendors")
async def list_org_vendors(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    items = await db.org_vendors.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/org/vendors")
async def create_org_vendor(body: OrgVendorCreate, request: Request, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "PURCHASE_MANAGER", "PROCUREMENT_MANAGER"):
        raise HTTPException(status_code=403, detail="Purchase role required")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()), "tenant_id": user["tenant_id"],
           "status": "APPROVED",  # ORG_ADMIN-onboarded org vendors are immediately usable for PO
           "created_at": now_iso(), "created_by": user["email"]}
    await db.org_vendors.insert_one(doc)
    return sanitize_doc(doc)


@api.patch("/org/vendors/{vid}")
async def update_org_vendor(vid: str, body: OrgVendorCreate, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "PURCHASE_MANAGER", "PROCUREMENT_MANAGER"):
        raise HTTPException(status_code=403, detail="Purchase role required")
    prev = await db.org_vendors.find_one({"id": vid, "tenant_id": user["tenant_id"]})
    if not prev:
        raise HTTPException(status_code=404, detail="Vendor not found")
    update = {**body.model_dump(exclude_none=True), "updated_at": now_iso()}
    await db.org_vendors.update_one({"id": vid}, {"$set": update})
    return sanitize_doc(await db.org_vendors.find_one({"id": vid}))


@api.delete("/org/vendors/{vid}")
async def delete_org_vendor(vid: str, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "PURCHASE_MANAGER"):
        raise HTTPException(status_code=403, detail="Forbidden")
    await db.org_vendors.delete_one({"id": vid, "tenant_id": user["tenant_id"]})
    return {"ok": True}


# ---------- Org profile (company details + logo) ----------
class OrgProfilePatch(BaseModel):
    company_name: Optional[str] = None
    address: Optional[str] = None
    tax_id: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    logo_url: Optional[str] = None
    primary_color: Optional[str] = None


@api.get("/org/profile")
async def get_org_profile(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    t = await db.tenants.find_one({"id": user["tenant_id"]})
    if not t:
        raise HTTPException(status_code=404, detail="Tenant not found")
    branding = t.get("branding") or {}
    return {
        "tenant_id": t["id"],
        "name": t.get("name"),
        "slug": t.get("slug"),
        "company_name": branding.get("company_name") or t.get("name"),
        "logo_url": branding.get("logo_url"),
        "primary_color": branding.get("primary_color"),
        "address": t.get("address"),
        "tax_id": t.get("tax_id"),
        "contact_email": t.get("contact_email"),
        "contact_phone": t.get("contact_phone"),
    }


@api.patch("/org/profile")
async def patch_org_profile(body: OrgProfilePatch, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Org admin only")
    tid = user.get("tenant_id")
    if not tid:
        raise HTTPException(status_code=400, detail="Tenant required")
    upd = {}
    if body.company_name is not None:
        upd["branding.company_name"] = body.company_name
        upd["name"] = body.company_name
    if body.logo_url is not None:
        upd["branding.logo_url"] = body.logo_url
    if body.primary_color is not None:
        upd["branding.primary_color"] = body.primary_color
    for k in ("address", "tax_id", "contact_email", "contact_phone"):
        v = getattr(body, k)
        if v is not None:
            upd[k] = v
    upd["updated_at"] = now_iso()
    await db.tenants.update_one({"id": tid}, {"$set": upd})
    return await get_org_profile(user)


# ---------- Customers search (for ledger autocomplete) ----------
@api.get("/org/customers/search")
async def search_customers(q: str = "", user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    qx = q.strip().lower()
    pipeline = [
        {"$match": {"tenant_id": user["tenant_id"]}},
        {"$group": {"_id": "$customer_email", "name": {"$first": "$customer_name"}, "outstanding": {"$sum": "$outstanding"}}},
    ]
    out = []
    async for r in db.sales_invoices.aggregate(pipeline):
        em = r.get("_id") or ""
        nm = r.get("name") or ""
        if qx and qx not in em.lower() and qx not in nm.lower():
            continue
        out.append({"email": em, "name": nm, "outstanding": r.get("outstanding") or 0})
        if len(out) >= 30:
            break
    return out


# ---------- Org dispatches (lightweight dispatch register) ----------
class DispatchLineItem(BaseModel):
    product_id: Optional[str] = None
    product_code: Optional[str] = None
    product_name: str
    size: Optional[str] = None
    hsn_code: Optional[str] = None
    quantity: float
    unit: str = "box"
    unit_price: float = 0


class OrgDispatchCreate(BaseModel):
    customer_name: str
    customer_email: Optional[str] = None
    distributor_id: Optional[str] = None
    distributor_name: Optional[str] = None
    invoice_number: Optional[str] = None
    eway_bill_no: Optional[str] = None
    challan_number: Optional[str] = None
    vehicle_no: Optional[str] = None
    driver_name: Optional[str] = None
    total_sqm: float = 0
    total_value: float = 0
    gst_percent: float = 18.0
    gst_amount: float = 0
    tds_percent: float = 0
    tds_amount: float = 0
    freight: float = 0
    sales_order_id: Optional[str] = None
    sales_order_number: Optional[str] = None
    notes: Optional[str] = None
    received_challan_url: Optional[str] = None
    lines: Optional[List[DispatchLineItem]] = None
    status: Literal["LOADING", "DISPATCHED", "DELIVERED"] = "DISPATCHED"


@api.get("/org/dispatches")
async def list_org_dispatches(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    out = []
    async for d in db.org_dispatches.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).limit(200):
        out.append(sanitize_doc(d))
    return out


@api.post("/org/dispatches")
async def create_org_dispatch(body: OrgDispatchCreate, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "DISPATCH_MANAGER", "DISPATCH_EXECUTIVE", "WAREHOUSE_MANAGER"):
        raise HTTPException(status_code=403, detail="Dispatch role required")
    dispatch_id = str(uuid.uuid4())
    tid = user["tenant_id"]
    number = await _next_series_number(tid, "DSP")

    lines = [li.model_dump() for li in (body.lines or [])]
    # Compute totals authoritatively if lines are present
    subtotal = sum(float(li["quantity"]) * float(li.get("unit_price") or 0) for li in lines) if lines else float(body.total_value or 0)
    gst_pct = float(body.gst_percent or 0)
    tds_pct = float(body.tds_percent or 0)
    gst_amt = float(body.gst_amount or (subtotal * gst_pct / 100.0))
    tds_amt = float(body.tds_amount or (subtotal * tds_pct / 100.0))
    freight = float(body.freight or 0)
    total_value = subtotal + gst_amt - tds_amt + freight if lines else float(body.total_value or 0)

    doc = {
        **body.model_dump(),
        "id": dispatch_id,
        "tenant_id": tid,
        "number": number,
        "lines": lines,
        "subtotal": subtotal,
        "gst_amount": round(gst_amt, 2),
        "tds_amount": round(tds_amt, 2),
        "total_value": round(total_value, 2),
        # Auto-generated sequential doc numbers when not provided
        "invoice_number": body.invoice_number or await _next_series_number(tid, "INV"),
        "eway_bill_no": body.eway_bill_no or await _next_series_number(tid, "EW"),
        "challan_number": body.challan_number or await _next_series_number(tid, "CH"),
        "created_at": now_iso(),
        "created_by": user["email"],
    }
    await db.org_dispatches.insert_one(doc)

    # Auto-create sales invoice + customer ledger entry so this dispatch shows up in Finance → Receivables
    inv_id = str(uuid.uuid4())
    invoice_number = doc["invoice_number"]  # already assigned above
    inv_date = doc["created_at"]
    try:
        due_dt = datetime.now(timezone.utc) + timedelta(days=30)
        due_iso = due_dt.isoformat()
    except Exception:
        due_iso = doc["created_at"]

    sales_inv = {
        "id": inv_id,
        "tenant_id": tid,
        "number": invoice_number,
        "dispatch_id": dispatch_id,
        "dispatch_number": doc["number"],
        "customer_name": doc["customer_name"],
        "customer_email": (doc.get("customer_email") or "").lower() or None,
        "customer_gstin": doc.get("customer_gstin"),
        "invoice_date": inv_date,
        "due_date": due_iso,
        "lines": doc["lines"],
        "subtotal": doc.get("subtotal", 0),
        "gst_amount": doc.get("gst_amount", 0),
        "tds_amount": doc.get("tds_amount", 0),
        "freight": doc.get("freight", 0),
        "total": doc.get("total_value", 0),
        "outstanding": doc.get("total_value", 0),
        "status": "OPEN",
        "sales_order_number": doc.get("sales_order_number"),
        "created_by": user["email"],
        "created_at": inv_date,
    }
    await db.sales_invoices.insert_one(sales_inv)
    if sales_inv["customer_email"]:
        await _post_customer_ledger(
            tid, sales_inv["customer_email"], sales_inv["customer_name"],
            "INVOICE", inv_id, invoice_number,
            float(sales_inv["total"]), inv_date,
            f"Dispatch {doc['number']} — {invoice_number}",
        )

    return sanitize_doc(doc)


@api.get("/org/dispatches/{did}/pdf/{kind}")
async def download_dispatch_pdf(did: str, kind: str, user: dict = Depends(require_approved)):
    """kind = invoice | eway | challan"""
    if kind not in ("invoice", "eway", "challan"):
        raise HTTPException(status_code=400, detail="Invalid document kind")
    dsp = await db.org_dispatches.find_one({"id": did, "tenant_id": user["tenant_id"]})
    if not dsp:
        raise HTTPException(status_code=404, detail="Dispatch not found")
    tenant = await db.tenants.find_one({"id": user["tenant_id"]}) or {}
    from docs_pdf import generate_dispatch_pdf
    pdf_path = generate_dispatch_pdf(dsp, tenant, kind=kind)
    from fastapi.responses import FileResponse
    filename = f"{kind}-{dsp.get('number')}.pdf"
    return FileResponse(pdf_path, media_type="application/pdf", filename=filename)


@api.get("/procurement/purchase-orders/{po_id}/pdf")
async def download_po_pdf(po_id: str, user: dict = Depends(require_approved)):
    po = await db.purchase_orders.find_one({"id": po_id, "tenant_id": user["tenant_id"]})
    if not po:
        raise HTTPException(status_code=404, detail="PO not found")
    tenant = await db.tenants.find_one({"id": user["tenant_id"]}) or {}
    from docs_pdf import generate_po_pdf
    pdf_path = generate_po_pdf(po, tenant)
    from fastapi.responses import FileResponse
    filename = f"po-{po.get('number', po_id)}.pdf"
    return FileResponse(pdf_path, media_type="application/pdf", filename=filename)


# ---------------- Public share-link generation (client-side WhatsApp/Email sharing) ----------------
class ShareLinkRequest(BaseModel):
    doc_type: str  # "dispatch" | "po" | "sales_invoice" | "vendor_invoice"
    doc_id: str
    kind: Optional[str] = None  # for dispatch only: invoice | eway | challan
    ttl_days: int = 30


@api.post("/org/documents/share-link")
async def create_document_share_link(body: ShareLinkRequest, request: Request, user: dict = Depends(require_approved)):
    """Generate a short-lived, signed URL that lets the recipient download the PDF without logging in.

    Recipient uses the returned public_url in WhatsApp/Email — no auth required.
    Token embeds tenant_id + doc_type + doc_id + kind + exp; validated server-side.
    """
    if body.doc_type not in ("dispatch", "po", "sales_invoice", "vendor_invoice"):
        raise HTTPException(status_code=400, detail="Invalid doc_type")
    if body.doc_type == "dispatch" and body.kind not in ("invoice", "eway", "challan"):
        raise HTTPException(status_code=400, detail="dispatch requires kind ∈ {invoice, eway, challan}")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    ttl = max(1, min(int(body.ttl_days or 30), 90))
    payload = {
        "sub": body.doc_id,
        "type": "doc_share",
        "doc_type": body.doc_type,
        "doc_id": body.doc_id,
        "kind": body.kind,
        "tenant_id": user["tenant_id"],
        "exp": datetime.now(timezone.utc) + timedelta(days=ttl),
        "iss_by": user["email"],
    }
    token = jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)
    path = f"/api/public/share/{token}"

    # Build a short code + summary details for a nicer, named share preview.
    # Recipients get a short URL like {FRONTEND}/s/{code} that renders the document
    # summary (customer / number / amount / date) with a "Download PDF" CTA.
    import secrets as _secrets
    short_code = _secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:10]
    details: Dict[str, Any] = {"doc_type": body.doc_type, "kind": body.kind}
    tenant = await db.tenants.find_one({"id": user["tenant_id"]}) or {}
    details["issuer"] = tenant.get("name") or "Your supplier"
    try:
        if body.doc_type == "dispatch":
            dsp = await db.org_dispatches.find_one({"id": body.doc_id, "tenant_id": user["tenant_id"]}) or {}
            number = {"invoice": dsp.get("invoice_number"), "eway": dsp.get("eway_bill_no"),
                      "challan": dsp.get("challan_number")}.get(body.kind or "invoice") or dsp.get("number")
            details.update({
                "number": number,
                "customer_name": dsp.get("customer_name"),
                "amount": dsp.get("total_value"),
                "date": dsp.get("created_at"),
                "status": dsp.get("status"),
            })
        elif body.doc_type == "po":
            po = await db.purchase_orders.find_one({"id": body.doc_id, "tenant_id": user["tenant_id"]}) or {}
            details.update({
                "number": po.get("number") or po.get("po_number"),
                "vendor_name": po.get("vendor_name") or (po.get("vendor") or {}).get("name"),
                "amount": po.get("total") or po.get("amount"),
                "date": po.get("created_at"),
                "status": po.get("status"),
            })
        elif body.doc_type == "sales_invoice":
            inv = await db.sales_invoices.find_one({"id": body.doc_id, "tenant_id": user["tenant_id"]}) or {}
            details.update({
                "number": inv.get("number"),
                "customer_name": inv.get("customer_name"),
                "amount": inv.get("total") or inv.get("amount"),
                "date": inv.get("created_at"),
                "status": inv.get("status"),
            })
        elif body.doc_type == "vendor_invoice":
            inv = await db.vendor_invoices.find_one({"id": body.doc_id, "tenant_id": user["tenant_id"]}) or {}
            details.update({
                "number": inv.get("number"),
                "vendor_name": inv.get("vendor_name"),
                "amount": inv.get("total") or inv.get("amount"),
                "date": inv.get("created_at"),
                "status": inv.get("status"),
            })
    except Exception:
        pass

    # Ensure unique short_code (retry once on collision)
    if await db.doc_share_links.find_one({"code": short_code}):
        short_code = _secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:12]
    await db.doc_share_links.insert_one({
        "id": str(uuid.uuid4()),
        "code": short_code,
        "token": token,
        "tenant_id": user["tenant_id"],
        "doc_type": body.doc_type,
        "doc_id": body.doc_id,
        "kind": body.kind,
        "details": details,
        "created_at": now_iso(),
        "expires_at": payload["exp"].isoformat(),
    })

    await log_audit(user, "document.share_link.create", body.doc_type, body.doc_id,
                    new={"kind": body.kind, "ttl_days": ttl, "short_code": short_code}, request=request)
    return {
        "token": token,
        "path": path,
        "short_code": short_code,
        "short_path": f"/s/{short_code}",
        "details": details,
        "expires_at": payload["exp"].isoformat(),
    }


@api.get("/public/share-code/{code}")
async def public_share_meta(code: str):
    """Public metadata for a share code — used by the share landing page."""
    rec = await db.doc_share_links.find_one({"code": code})
    if not rec:
        raise HTTPException(status_code=404, detail="Share link not found")
    # verify token not expired
    try:
        jwt.decode(rec["token"], get_jwt_secret(), algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=410, detail="Share link has expired")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid share link")
    return {
        "code": rec["code"],
        "doc_type": rec.get("doc_type"),
        "kind": rec.get("kind"),
        "details": rec.get("details") or {},
        "download_path": f"/api/public/share-code/{code}/pdf",
        "expires_at": rec.get("expires_at"),
    }


@api.get("/public/share-code/{code}/pdf")
async def public_share_code_pdf(code: str):
    """Resolve short code → JWT token → PDF stream. Same public access as JWT link."""
    rec = await db.doc_share_links.find_one({"code": code})
    if not rec:
        raise HTTPException(status_code=404, detail="Share link not found")
    return await public_share_pdf(rec["token"])


@api.get("/public/share/{token}")
async def public_share_pdf(token: str):
    """Public PDF download using a signed share token. No auth header required — the JWT is the auth."""
    from fastapi.responses import FileResponse
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=410, detail="Share link has expired")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid share link")
    if payload.get("type") != "doc_share":
        raise HTTPException(status_code=401, detail="Invalid token type")
    tenant_id = payload.get("tenant_id")
    doc_type = payload.get("doc_type")
    doc_id = payload.get("doc_id")
    kind = payload.get("kind")
    tenant = await db.tenants.find_one({"id": tenant_id}) or {}
    if doc_type == "dispatch":
        dsp = await db.org_dispatches.find_one({"id": doc_id, "tenant_id": tenant_id})
        if not dsp:
            raise HTTPException(status_code=404, detail="Dispatch not found")
        from docs_pdf import generate_dispatch_pdf
        pdf_path = generate_dispatch_pdf(dsp, tenant, kind=kind or "invoice")
        fname = f"{kind or 'invoice'}-{dsp.get('number', doc_id)}.pdf"
    elif doc_type == "po":
        po = await db.purchase_orders.find_one({"id": doc_id, "tenant_id": tenant_id})
        if not po:
            raise HTTPException(status_code=404, detail="PO not found")
        from docs_pdf import generate_po_pdf
        pdf_path = generate_po_pdf(po, tenant)
        fname = f"po-{po.get('number', doc_id)}.pdf"
    elif doc_type == "sales_invoice":
        inv = await db.sales_invoices.find_one({"id": doc_id, "tenant_id": tenant_id})
        if not inv:
            raise HTTPException(status_code=404, detail="Sales invoice not found")
        # Reuse dispatch invoice PDF when linked, else generate a lightweight standalone invoice PDF
        if inv.get("dispatch_id"):
            dsp = await db.org_dispatches.find_one({"id": inv["dispatch_id"], "tenant_id": tenant_id})
            if dsp:
                from docs_pdf import generate_dispatch_pdf
                pdf_path = generate_dispatch_pdf(dsp, tenant, kind="invoice")
                fname = f"invoice-{inv.get('number', doc_id)}.pdf"
            else:
                raise HTTPException(status_code=404, detail="Linked dispatch not found")
        else:
            raise HTTPException(status_code=400, detail="This invoice has no PDF available yet")
    elif doc_type == "vendor_invoice":
        inv = await db.vendor_invoices.find_one({"id": doc_id, "tenant_id": tenant_id})
        if not inv:
            raise HTTPException(status_code=404, detail="Vendor invoice not found")
        po = await db.purchase_orders.find_one({"id": inv.get("po_id"), "tenant_id": tenant_id}) if inv.get("po_id") else None
        if po:
            from docs_pdf import generate_po_pdf
            pdf_path = generate_po_pdf(po, tenant)
            fname = f"vendor-invoice-{inv.get('number', doc_id)}.pdf"
        else:
            raise HTTPException(status_code=400, detail="This vendor invoice has no PDF available yet")
    else:
        raise HTTPException(status_code=400, detail="Unsupported doc_type")
    return FileResponse(pdf_path, media_type="application/pdf", filename=fname)


@api.patch("/org/dispatches/{did}")
async def update_org_dispatch(did: str, body: dict, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "DISPATCH_MANAGER", "DISPATCH_EXECUTIVE", "WAREHOUSE_MANAGER", "DISTRIBUTOR", "VENDOR_ADMIN"):
        raise HTTPException(status_code=403, detail="Dispatch role required")
    await db.org_dispatches.update_one({"id": did, "tenant_id": user["tenant_id"]},
                                        {"$set": {**body, "updated_at": now_iso()}})
    return sanitize_doc(await db.org_dispatches.find_one({"id": did}))


@api.delete("/org/dispatches/{did}")
async def delete_org_dispatch(did: str, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "DISPATCH_MANAGER", "WAREHOUSE_MANAGER"):
        raise HTTPException(status_code=403, detail="Dispatch role required")
    res = await db.org_dispatches.delete_one({"id": did, "tenant_id": user["tenant_id"]})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Dispatch not found")
    return {"ok": True}


# ---------- User price-access toggle ----------
@api.patch("/org/users/{user_id}/price-access")
async def toggle_price_access(user_id: str, body: dict, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Org admin only")
    target = await db.users.find_one({"id": user_id, "tenant_id": user.get("tenant_id")})
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    await db.users.update_one({"id": user_id}, {"$set": {"price_access": bool(body.get("price_access", False))}})
    return {"id": user_id, "price_access": bool(body.get("price_access", False))}


# ---------- Sales-order status edit (for Production tracker) ----------
class SalesOrderPatch(BaseModel):
    status: Optional[str] = None
    production_status: Optional[str] = None
    notes: Optional[str] = None


@api.patch("/manufacturing/sales-orders/{oid}")
async def patch_sales_order(oid: str, body: SalesOrderPatch, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "PRODUCTION_MANAGER", "SALES_MANAGER", "SALES_MARKETING_MANAGER"):
        raise HTTPException(status_code=403, detail="Production/Sales role required")
    upd = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    upd["updated_at"] = now_iso()
    # Try sales_orders first, then orders
    res = await db.sales_orders.update_one({"id": oid, "tenant_id": user["tenant_id"]}, {"$set": upd})
    if res.matched_count == 0:
        await db.orders.update_one({"id": oid, "tenant_id": user["tenant_id"]}, {"$set": upd})
    # If now accepted+pending and production_status QUEUED, auto-create production order
    if (upd.get("status") in ("ACCEPTED", "PENDING") or upd.get("production_status") == "QUEUED"):
        order = await db.sales_orders.find_one({"id": oid}) or await db.orders.find_one({"id": oid})
        if order:
            existing_po = await db.production_orders.find_one({"tenant_id": user["tenant_id"], "source_sales_order_id": oid})
            if not existing_po:
                # compute total qty
                total_qty = sum((li.get("quantity") or 0) for li in (order.get("lines") or [])) or order.get("quantity") or 0
                # available finished stock — sum across FINISHED items
                bal_cur = db.stock_balances.aggregate([
                    {"$match": {"tenant_id": user["tenant_id"]}},
                    {"$lookup": {"from": "items", "localField": "item_id", "foreignField": "id", "as": "item"}},
                    {"$match": {"item.item_type": "FINISHED"}},
                    {"$group": {"_id": None, "qty": {"$sum": "$quantity"}}},
                ])
                avail = 0
                async for r in bal_cur:
                    avail = r.get("qty") or 0
                deficit = max(0, total_qty - avail)
                if deficit > 0:
                    po_doc = {
                        "id": str(uuid.uuid4()),
                        "tenant_id": user["tenant_id"],
                        "number": f"PO-PROD-{uuid.uuid4().hex[:6].upper()}",
                        "source_sales_order_id": oid,
                        "source_sales_order_number": order.get("number"),
                        "product_name": (order.get("lines") or [{}])[0].get("item_name") or "Sales order item",
                        "quantity": deficit,
                        "available_stock_at_create": avail,
                        "ordered_qty": total_qty,
                        "current_stage": "RAW_MATERIAL",
                        "status": "QUEUED",
                        "created_at": now_iso(),
                        "created_by": user["email"],
                        "stage_updates": [],
                    }
                    await db.production_orders.insert_one(po_doc)
                    # Notify Production Managers
                    async for pm in db.users.find({"tenant_id": user["tenant_id"], "role": "PRODUCTION_MANAGER"}):
                        await db.notifications.insert_one({
                            "id": str(uuid.uuid4()), "user_id": pm["id"],
                            "title": "New production order auto-created",
                            "body": f"{po_doc['number']} · qty {deficit} for order {order.get('number')}",
                            "link": "/org/production/runs", "kind": "info",
                            "read": False, "created_at": now_iso(),
                        })
    return {"ok": True}


@api.post("/manufacturing/production-orders/{pid}/stage-update")
async def production_stage_update(pid: str, body: dict, user: dict = Depends(require_approved)):
    """Production sub-roles post status update on a production order."""
    if user["role"] not in ("ORG_ADMIN", "PRODUCTION_MANAGER", "G_LINE", "G_PREPARATION", "POLISHING", "DESIGN", "KILN", "LAB", "QC_QA",
                            "MAINTENANCE_ELECTRICAL", "MAINTENANCE_MECHANICAL"):
        raise HTTPException(status_code=403, detail="Production role required")
    upd_doc = {
        "id": str(uuid.uuid4()),
        "stage": body.get("stage") or user["role"],
        "status": body.get("status") or "IN_PROGRESS",
        "note": body.get("note") or "",
        "actor": user["email"],
        "actor_role": user["role"],
        "at": now_iso(),
    }
    await db.production_orders.update_one(
        {"id": pid, "tenant_id": user["tenant_id"]},
        {"$push": {"stage_updates": upd_doc},
         "$set": {f"stage_status.{upd_doc['stage']}": upd_doc["status"], "updated_at": now_iso()}}
    )
    return upd_doc


# ---------- CA Audit drill-down listings ----------
AUDIT_KIND_TO_COLLECTION = {
    "users": "users", "items": "items", "warehouses": "warehouses",
    "purchase_orders": "purchase_orders", "requisitions": "purchase_requisitions",
    "grns": "grns", "sales_invoices": "sales_invoices", "payments": "payments",
    "credit_notes": "credit_notes", "production_orders": "production_orders",
    "qc_inspections": "qc_inspections", "audit_events": "audit_events",
    "vendors": "org_vendors", "dispatches": "org_dispatches",
    "vendor_invoices": "vendor_invoices",
}


@api.get("/org/audit-detail/{kind}")
async def audit_detail(kind: str, user: dict = Depends(require_approved)):
    if user["role"] != "ORG_ADMIN":
        raise HTTPException(status_code=403, detail="Org admin only")
    col_name = AUDIT_KIND_TO_COLLECTION.get(kind)
    if not col_name:
        raise HTTPException(status_code=404, detail=f"Unknown audit kind: {kind}")
    col = getattr(db, col_name)
    rows = await col.find({"tenant_id": user.get("tenant_id")}).sort("created_at", -1).limit(500).to_list(500)
    return [sanitize_doc(r) for r in rows]


# ===========================================================================
# Daily stock snapshots · Production runs listing · Departments master
# ===========================================================================

ORG_DEPARTMENTS = [
    "PROCUREMENT", "STORE", "WAREHOUSE", "PRODUCTION", "QC", "MAINTENANCE",
    "FINANCE", "SALES", "DISPATCH", "ADMIN", "HR", "IT",
]


@api.get("/org/departments")
async def list_departments(user: dict = Depends(require_approved)):
    return ORG_DEPARTMENTS


# ---------- Daily stock snapshots (Hybrid: auto-compute + manual verify) ----------
async def _compute_today_snapshot(tenant_id: str, item_types: list, target_date: str):
    """Build today's snapshot from yesterday's closing + today's movements.
    item_types groups the items (raw vs finished)."""
    yest = (datetime.fromisoformat(target_date) - timedelta(days=1)).date().isoformat()
    today = target_date  # YYYY-MM-DD

    # Items in scope
    items = await db.items.find({"tenant_id": tenant_id, "item_type": {"$in": item_types}}).to_list(2000)
    out = []
    for it in items:
        # opening = yesterday's closing snapshot if any
        prev = await db.stock_daily_snapshots.find_one({
            "tenant_id": tenant_id, "item_id": it["id"], "date": yest
        })
        if prev:
            opening = prev.get("closing", 0)
        else:
            # fallback: balance excluding today's movements
            bal_cur = db.stock_balances.aggregate([
                {"$match": {"tenant_id": tenant_id, "item_id": it["id"]}},
                {"$group": {"_id": None, "q": {"$sum": "$quantity"}}}
            ])
            opening = 0
            async for r in bal_cur:
                opening = r.get("q") or 0

        # today's IN / OUT / CONSUMPTION movements
        mv_cur = db.stock_movements.aggregate([
            {"$match": {"tenant_id": tenant_id, "item_id": it["id"],
                        "created_at": {"$gte": today + "T00:00:00", "$lt": today + "T23:59:59"}}},
            {"$group": {"_id": "$movement_type", "q": {"$sum": "$quantity"}}}
        ])
        in_qty = out_qty = consumption = 0
        async for r in mv_cur:
            mt = r["_id"]
            if mt == "IN":
                in_qty += r.get("q") or 0
            elif mt == "OUT":
                out_qty += r.get("q") or 0
            elif mt == "CONSUMPTION":
                consumption += r.get("q") or 0
        closing = opening + in_qty - out_qty - consumption
        existing = await db.stock_daily_snapshots.find_one({"tenant_id": tenant_id, "item_id": it["id"], "date": today})
        is_locked = bool(existing and existing.get("locked"))
        # When the row is locked, the manager-verified closing is the source of truth.
        effective_closing = existing.get("closing") if (existing and is_locked) else closing
        out.append({
            "id": (existing or {}).get("id") or str(uuid.uuid4()),
            "date": today,
            "item_id": it["id"], "item_sku": it["sku"], "item_name": it["name"], "item_type": it["item_type"],
            "unit": it.get("unit"),
            "opening": opening, "in": in_qty, "out": out_qty,
            "consumption": consumption, "closing": effective_closing,
            "locked": is_locked,
            "locked_by": (existing or {}).get("locked_by"),
            "locked_at": (existing or {}).get("locked_at"),
            "verified_note": (existing or {}).get("verified_note"),
        })
    return out


@api.get("/org/stock-daily")
async def list_stock_daily(category: str = "raw", days: int = 14, user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    raw_types = ["RAW", "PACKING", "CONSUMABLE"]
    finished_types = ["FINISHED", "SEMI_FINISHED", "TRADING"]
    types = raw_types if category == "raw" else finished_types

    today = datetime.now(timezone.utc).date()
    # Past `days-1` historical (read-only) + today (computed)
    history = []
    for delta in range(1, days):
        d = (today - timedelta(days=delta)).isoformat()
        async for r in db.stock_daily_snapshots.find({"tenant_id": user["tenant_id"], "date": d}).sort("item_sku", 1):
            if r.get("item_type") in types:
                history.append(sanitize_doc(r))
    todays = await _compute_today_snapshot(user["tenant_id"], types, today.isoformat())
    return {"today": todays, "history": history, "today_date": today.isoformat()}


class StockDailyVerify(BaseModel):
    item_id: str
    closing_override: Optional[float] = None
    note: Optional[str] = None


@api.post("/org/stock-daily/verify")
async def verify_stock_daily(body: StockDailyVerify, user: dict = Depends(require_approved)):
    """Store Manager (raw) or Warehouse Manager (finished) confirms today's snapshot."""
    if user["role"] not in ("ORG_ADMIN", "STORE_MANAGER", "WAREHOUSE_MANAGER", "INVENTORY_MANAGER"):
        raise HTTPException(status_code=403, detail="Store/Warehouse role required")
    today = datetime.now(timezone.utc).date().isoformat()
    item = await db.items.find_one({"id": body.item_id, "tenant_id": user["tenant_id"]})
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    is_raw = item.get("item_type") in ("RAW", "PACKING", "CONSUMABLE")
    # role guard: STORE_MANAGER for raw, WAREHOUSE_MANAGER for finished
    if user["role"] == "STORE_MANAGER" and not is_raw:
        raise HTTPException(status_code=403, detail="Store Manager can lock raw materials only")
    if user["role"] == "WAREHOUSE_MANAGER" and is_raw:
        raise HTTPException(status_code=403, detail="Warehouse Manager can lock finished goods only")
    # auto-compute baseline then override + lock
    snap_rows = await _compute_today_snapshot(user["tenant_id"],
                                              ["RAW", "PACKING", "CONSUMABLE"] if is_raw else ["FINISHED", "SEMI_FINISHED", "TRADING"],
                                              today)
    snap = next((s for s in snap_rows if s["item_id"] == body.item_id), None)
    if not snap:
        raise HTTPException(status_code=404, detail="Snapshot not available")
    closing = body.closing_override if body.closing_override is not None else snap["closing"]
    doc = {
        "id": str(uuid.uuid4()),
        "tenant_id": user["tenant_id"],
        "date": today,
        "item_id": item["id"], "item_sku": item["sku"], "item_name": item["name"],
        "item_type": item["item_type"], "unit": item.get("unit"),
        "opening": snap["opening"], "in": snap["in"], "out": snap["out"],
        "consumption": snap["consumption"], "closing": closing,
        "locked": True, "locked_by": user["email"], "locked_at": now_iso(),
        "verified_note": body.note,
        "created_at": now_iso(),
    }
    # upsert (date+item unique)
    await db.stock_daily_snapshots.update_one(
        {"tenant_id": user["tenant_id"], "date": today, "item_id": item["id"]},
        {"$set": doc}, upsert=True,
    )
    return doc


# ---------- Production runs (full list with stage status grid) ----------
@api.get("/manufacturing/production-orders")
async def list_production_orders(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    rows = await db.production_orders.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).limit(200).to_list(200)
    return [sanitize_doc(r) for r in rows]


@api.get("/manufacturing/production-orders/{pid}")
async def get_production_order(pid: str, user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    doc = await db.production_orders.find_one({"id": pid, "tenant_id": user["tenant_id"]})
    if not doc:
        raise HTTPException(status_code=404, detail="Production order not found")
    return sanitize_doc(doc)


# Update overall status + stage_status keys directly (Production Manager convenience)
class ProductionOrderPatch(BaseModel):
    status: Optional[str] = None
    stage_status: Optional[dict] = None
    current_stage: Optional[str] = None
    notes: Optional[str] = None


@api.patch("/manufacturing/production-orders/{pid}")
async def patch_production_order(pid: str, body: ProductionOrderPatch, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "PRODUCTION_MANAGER", "G_LINE", "G_PREPARATION",
                            "POLISHING", "DESIGN", "KILN", "LAB", "QC_QA",
                            "MAINTENANCE_ELECTRICAL", "MAINTENANCE_MECHANICAL"):
        raise HTTPException(status_code=403, detail="Production role required")
    tid = user.get("tenant_id")
    existing = await db.production_orders.find_one({"id": pid, "tenant_id": tid})
    if not existing:
        raise HTTPException(status_code=404, detail="Production order not found")
    upd = {}
    if body.status is not None:
        upd["status"] = body.status
    if body.current_stage is not None:
        upd["current_stage"] = body.current_stage
    if body.notes is not None:
        upd["notes"] = body.notes
    if body.stage_status:
        # merge into existing dict
        merged = {**(existing.get("stage_status") or {}), **body.stage_status}
        upd["stage_status"] = merged
    upd["updated_at"] = now_iso()
    await db.production_orders.update_one({"id": pid, "tenant_id": tid}, {"$set": upd})
    return sanitize_doc(await db.production_orders.find_one({"id": pid}))


# ===========================================================================
# Generic file upload · Customers master · Departments extension · Production sync
# ===========================================================================

ALLOWED_DOC_TYPES = {
    "image/png", "image/jpeg", "image/jpg", "image/webp",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",  # xlsx
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # docx
    "application/msword", "application/vnd.ms-excel",
    "text/csv", "text/plain",
}
MAX_DOC_BYTES = 8 * 1024 * 1024  # 8 MB


@api.post("/org/upload")
async def org_upload_file(file: UploadFile = File(...), user: dict = Depends(require_approved)):
    """Generic file upload for vendor/customer KYC, invoice templates, etc."""
    if not user.get("tenant_id"):
        raise HTTPException(status_code=400, detail="Tenant required")
    ct = file.content_type or "application/octet-stream"
    if ct not in ALLOWED_DOC_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {ct}")
    data = await file.read()
    if len(data) > MAX_DOC_BYTES:
        raise HTTPException(status_code=400, detail="File too large (max 8MB)")
    ext = (file.filename or "doc").split(".")[-1].lower()
    path = f"{APP_NAME}/tenants/{user['tenant_id']}/docs/{uuid.uuid4().hex[:8]}.{ext}"
    result = put_object(path, data, ct)
    await db.files.insert_one({
        "id": str(uuid.uuid4()), "storage_path": result["path"],
        "tenant_id": user["tenant_id"], "uploaded_by": user["id"],
        "original_filename": file.filename, "content_type": ct,
        "size": result.get("size", len(data)),
        "is_deleted": False, "created_at": now_iso(),
    })
    return {
        "url": f"/api/files/{result['path']}",
        "filename": file.filename,
        "content_type": ct,
        "size": len(data),
    }


# ---------- Customers master ----------
class OrgCustomerCreate(BaseModel):
    name: str
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    address: Optional[str] = None
    gstin: Optional[str] = None
    pan: Optional[str] = None
    category: Optional[str] = None
    credit_limit: Optional[float] = 0
    payment_terms: Optional[str] = None
    notes: Optional[str] = None
    gst_certificate_url: Optional[str] = None
    pan_card_url: Optional[str] = None
    incorporation_certificate_url: Optional[str] = None


@api.get("/org/customers")
async def list_org_customers(user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    items = await db.org_customers.find({"tenant_id": user["tenant_id"]}).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/org/customers")
async def create_org_customer(body: OrgCustomerCreate, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SALES_MANAGER", "SALES_MARKETING_MANAGER", "FINANCE_MANAGER"):
        raise HTTPException(status_code=403, detail="Sales/Finance role required")
    doc = {**body.model_dump(), "id": str(uuid.uuid4()),
           "tenant_id": user["tenant_id"], "created_at": now_iso(),
           "created_by": user["email"]}
    await db.org_customers.insert_one(doc)
    return sanitize_doc(doc)


@api.patch("/org/customers/{cid}")
async def update_org_customer(cid: str, body: OrgCustomerCreate, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SALES_MANAGER", "FINANCE_MANAGER"):
        raise HTTPException(status_code=403, detail="Sales/Finance role required")
    prev = await db.org_customers.find_one({"id": cid, "tenant_id": user["tenant_id"]})
    if not prev:
        raise HTTPException(status_code=404, detail="Customer not found")
    upd = {**body.model_dump(exclude_none=True), "updated_at": now_iso()}
    await db.org_customers.update_one({"id": cid}, {"$set": upd})
    return sanitize_doc(await db.org_customers.find_one({"id": cid}))


@api.delete("/org/customers/{cid}")
async def delete_org_customer(cid: str, user: dict = Depends(require_approved)):
    if user["role"] not in ("ORG_ADMIN", "SALES_MANAGER"):
        raise HTTPException(status_code=403, detail="Forbidden")
    await db.org_customers.delete_one({"id": cid, "tenant_id": user["tenant_id"]})
    return {"ok": True}


@api.get("/org/customers/template")
async def org_customers_template(_: dict = Depends(require_approved)):
    from fastapi.responses import PlainTextResponse
    csv = "name,contact_email,contact_phone,address,gstin,pan,category,credit_limit,payment_terms\n"
    csv += "Acme Ceramics,acme@example.com,+91-9999999999,\"Ahmedabad, GJ\",29ABCDE1234F1Z5,ABCDE1234F,Retailer,100000,Net 30\n"
    return PlainTextResponse(csv, headers={"Content-Disposition": "attachment; filename=org-customers-template.csv"})


@api.post("/org/customers/bulk")
async def bulk_upload_org_customers(body: dict, user: dict = Depends(require_approved)):
    if user.get("role") not in ("ORG_ADMIN", "SALES_MANAGER", "SALES_MARKETING_MANAGER", "FINANCE_MANAGER"):
        perms = await db.bulk_upload_permissions.find_one({"tenant_id": user["tenant_id"]}) or {}
        if user.get("role") not in (perms.get("permissions", {}).get("customers", []) or []):
            raise HTTPException(status_code=403, detail="Your role is not allowed to bulk-upload customers.")
    rows = body.get("customers") or []
    created, skipped, errors = 0, 0, []
    for i, r in enumerate(rows, start=1):
        if not r.get("name"):
            errors.append({"row": i, "error": "name required"}); continue
        try:
            r["credit_limit"] = float(r.get("credit_limit") or 0)
        except Exception:
            r["credit_limit"] = 0
        existing = await db.org_customers.find_one({"tenant_id": user["tenant_id"], "name": r.get("name")})
        if existing:
            skipped += 1; continue
        doc = {"id": str(uuid.uuid4()), "tenant_id": user["tenant_id"], **r,
               "created_at": now_iso(), "created_by": user["email"]}
        await db.org_customers.insert_one(doc)
        created += 1
    return {"created": created, "skipped_existing": skipped, "errors": errors, "total": len(rows)}


# ---------- Customers search now merges org_customers + invoice-derived ----------
@api.get("/org/customers/search-v2")
async def search_customers_v2(q: str = "", user: dict = Depends(require_approved)):
    if not user.get("tenant_id"):
        return []
    qx = q.strip().lower()
    out = []
    # 1) explicit org_customers
    async for c in db.org_customers.find({"tenant_id": user["tenant_id"]}).sort("name", 1):
        nm = c.get("name") or ""
        em = c.get("contact_email") or ""
        if qx and qx not in nm.lower() and qx not in em.lower():
            continue
        out.append({"id": c.get("id"), "name": nm, "email": em, "outstanding": 0,
                    "source": "master", "phone": c.get("contact_phone"), "gstin": c.get("gstin")})
    seen_emails = {c.get("email", "").lower() for c in out}
    # 2) invoice-derived
    pipeline = [
        {"$match": {"tenant_id": user["tenant_id"]}},
        {"$group": {"_id": "$customer_email", "name": {"$first": "$customer_name"}, "outstanding": {"$sum": "$outstanding"}}},
    ]
    async for r in db.sales_invoices.aggregate(pipeline):
        em = r.get("_id") or ""
        nm = r.get("name") or ""
        if em.lower() in seen_emails:
            continue
        if qx and qx not in em.lower() and qx not in nm.lower():
            continue
        out.append({"id": None, "name": nm, "email": em, "outstanding": r.get("outstanding") or 0,
                    "source": "invoice"})
        if len(out) >= 60:
            break
    return out


# ---------- Extended departments list (iter-18 user feedback) ----------
ORG_DEPARTMENTS_EXT = [
    "PROCUREMENT", "STORE", "WAREHOUSE",
    "PRODUCTION", "G_PREPARATION", "G_LINE", "KILN", "POLISHING", "DESIGN",
    "QC", "LAB", "MAINTENANCE_ELECTRICAL", "MAINTENANCE_MECHANICAL",
    "FINANCE", "SALES", "DISPATCH", "ADMIN", "HR", "IT",
]


@api.get("/org/departments-v2")
async def list_departments_v2(user: dict = Depends(require_approved)):
    return ORG_DEPARTMENTS_EXT


# ---------- Production runs: include in-flight sales orders even if no production_orders doc ----------
@api.get("/manufacturing/production-runs")
async def production_runs(user: dict = Depends(require_approved)):
    """Combined view: explicit production_orders + sales orders flagged for production."""
    if not user.get("tenant_id"):
        return []
    tid = user["tenant_id"]
    out = []
    seen_so = set()
    async for po in db.production_orders.find({"tenant_id": tid}).sort("created_at", -1):
        out.append({**sanitize_doc(po), "kind": "production_order"})
        if po.get("source_sales_order_id"):
            seen_so.add(po["source_sales_order_id"])

    # Pull sales orders with status ACCEPTED/PENDING/IN_PRODUCTION whose production_status indicates work
    so_query = {
        "tenant_id": tid,
        "$or": [
            {"status": {"$in": ["ACCEPTED", "PENDING"]}},
            {"production_status": {"$in": ["IN_PRODUCTION", "QUEUED", "READY"]}},
        ],
    }
    for coll_name in ("sales_orders", "orders"):
        coll = getattr(db, coll_name)
        async for so in coll.find(so_query).sort("created_at", -1):
            if so["id"] in seen_so:
                continue
            qty = sum((li.get("quantity") or 0) for li in (so.get("lines") or [])) or so.get("quantity") or 0
            out.append({
                "id": f"so-{so['id']}",
                "kind": "sales_order_shadow",
                "number": f"SO-SHADOW-{(so.get('number') or so['id'][:6]).upper()}",
                "source_sales_order_id": so["id"],
                "source_sales_order_number": so.get("number"),
                "product_name": (so.get("lines") or [{}])[0].get("item_name") or so.get("product_name") or "Sales order item",
                "quantity": qty,
                "status": so.get("production_status") or "QUEUED",
                "current_stage": "RAW_MATERIAL",
                "stage_status": {},
                "stage_updates": [],
                "customer_name": so.get("customer_name") or so.get("buyer_name"),
                "created_at": so.get("created_at"),
            })
            seen_so.add(so["id"])
    return out


# Final router registration — must be after every @api.* decorator above.


# ═══════════════════════════════════════════════════════════════
# ITER-29: Razorpay-ready payment gateway + Public registration + Super Admin approval
# ═══════════════════════════════════════════════════════════════

class PaymentGatewayConfig(BaseModel):
    provider: Literal["razorpay", "mock"] = "mock"
    razorpay_key_id: Optional[str] = None
    razorpay_key_secret: Optional[str] = None
    razorpay_webhook_secret: Optional[str] = None
    enabled: bool = True
    test_mode: bool = True


async def _get_active_gateway() -> Dict[str, Any]:
    """Return the current payment-gateway config. Falls back to MOCK if not configured yet."""
    cfg = await db.payment_configs.find_one({"key": "active"}) or {}
    val = cfg.get("value") or {}
    # Auto-elevate to razorpay when both keys are set (user's flow: paste keys → immediately live)
    if val.get("razorpay_key_id") and val.get("razorpay_key_secret") and val.get("enabled", True):
        val["provider"] = "razorpay"
    else:
        val["provider"] = "mock"
    return val


@api.get("/admin/payment-gateway")
async def admin_get_payment_gateway(_: dict = Depends(require_super_admin)):
    cfg = await db.payment_configs.find_one({"key": "active"}) or {}
    val = cfg.get("value") or {"provider": "mock", "enabled": True, "test_mode": True}
    # mask secret in response
    if val.get("razorpay_key_secret"):
        v = val["razorpay_key_secret"]
        val["razorpay_key_secret_masked"] = f"{v[:4]}…{v[-4:]}" if len(v) > 8 else "••••"
        val.pop("razorpay_key_secret", None)
    if val.get("razorpay_webhook_secret"):
        val["razorpay_webhook_secret_set"] = True
        val.pop("razorpay_webhook_secret", None)
    return val


@api.put("/admin/payment-gateway")
async def admin_put_payment_gateway(body: PaymentGatewayConfig, request: Request, user: dict = Depends(require_super_admin)):
    val = body.model_dump()
    # If secret fields are omitted, keep the existing ones (allows partial updates without leaking previously-set secret)
    existing = (await db.payment_configs.find_one({"key": "active"}) or {}).get("value") or {}
    for k in ("razorpay_key_secret", "razorpay_webhook_secret"):
        if not val.get(k):
            val[k] = existing.get(k)
    await db.payment_configs.update_one({"key": "active"}, {"$set": {"value": val, "updated_at": now_iso()}}, upsert=True)
    await log_audit(user, "payment_gateway.update", "config", "active",
                    new={"provider": val.get("provider"), "enabled": val.get("enabled"),
                         "test_mode": val.get("test_mode"), "key_id_set": bool(val.get("razorpay_key_id"))},
                    request=request)
    active = await _get_active_gateway()
    return {"provider": active["provider"], "enabled": active.get("enabled", True), "test_mode": active.get("test_mode", True)}


# ───────── Plan trial-config admin (Super Admin can set 14 / 30 / custom days / date range) ─────────
class PlanTrialConfig(BaseModel):
    mode: Literal["days", "date_range"] = "days"
    days: Optional[int] = None            # 14, 30, or any custom
    start_date: Optional[str] = None      # ISO
    end_date: Optional[str] = None        # ISO
    presets: Optional[List[int]] = None   # [14, 30] etc


@api.get("/admin/platform-plans/{code}/trial-config")
async def get_plan_trial_config(code: str, _: dict = Depends(require_super_admin)):
    p = await db.platform_plans.find_one({"code": code.upper()})
    if not p:
        raise HTTPException(status_code=404, detail="Plan not found")
    return p.get("trial_config") or {"mode": "days", "days": p.get("trial_days", 14),
                                     "presets": [14, 30]}


@api.put("/admin/platform-plans/{code}/trial-config")
async def put_plan_trial_config(code: str, body: PlanTrialConfig, request: Request, user: dict = Depends(require_super_admin)):
    p = await db.platform_plans.find_one({"code": code.upper()})
    if not p:
        raise HTTPException(status_code=404, detail="Plan not found")
    tc = body.model_dump()
    await db.platform_plans.update_one({"code": code.upper()}, {"$set": {"trial_config": tc, "updated_at": now_iso()}})
    await log_audit(user, "platform_plan.trial_config", "plan", code, new=tc, request=request)
    return tc


# ───────── Public registration + payment order (mock-first, Razorpay-ready) ─────────
class PublicRegisterInit(BaseModel):
    portal: Literal["ORGANIZATION", "DISTRIBUTOR", "VENDOR"]
    plan_code: str
    billing_cycle: Literal["MONTHLY", "YEARLY", "TRIAL"] = "MONTHLY"
    company_name: str
    contact_name: str
    email: EmailStr
    phone: Optional[str] = None
    address: Optional[str] = None
    gstin: Optional[str] = None
    message: Optional[str] = None
    # Free-trial specifics (only when billing_cycle == "TRIAL")
    trial_mode: Optional[Literal["days", "date_range"]] = None
    trial_days: Optional[int] = None
    trial_start: Optional[str] = None
    trial_end: Optional[str] = None


@api.post("/public/register/init")
async def public_register_init(body: PublicRegisterInit):
    """Public: user submits registration for a portal + plan.
    - TRIAL: created immediately in PENDING_APPROVAL with trial config → Super Admin sees it in the notifications inbox.
    - Paid: created in PENDING_PAYMENT → client must then complete payment (Razorpay or mock).
    """
    plan = await db.platform_plans.find_one({"code": body.plan_code.upper(), "active": True})
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found or inactive")
    if plan.get("portal_kind") and plan.get("portal_kind") != body.portal:
        # Some plans are portal-specific; if plan has portal_kind set, enforce it
        raise HTTPException(status_code=400, detail=f"Plan {body.plan_code} is not available for {body.portal} portal.")

    # --- iter-36 Duplicate-email guard ---
    # Prevents the confusing "3 welcome emails / only the last one works" bug that
    # happens when a user re-submits registration for the same email under different
    # portals. Each approval used to rotate the user's password + tenant + role,
    # silently invalidating every prior welcome email.
    submitted_email = (body.email or "").lower().strip()
    if submitted_email:
        existing_user = await db.users.find_one({"email": submitted_email})
        if existing_user and existing_user.get("account_status") != "REJECTED":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"An account already exists for {submitted_email}. "
                    f"Please sign in with your existing credentials or use “Forgot password”. "
                    f"If you never received your welcome email, contact support@projexino.com."
                ),
            )
        existing_pending = await db.pending_registrations.find_one({
            "email": {"$regex": f"^{re.escape(submitted_email)}$", "$options": "i"},
            "status": {"$in": ["PENDING_APPROVAL", "PENDING_PAYMENT"]},
        })
        if existing_pending:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"You already have a pending registration for {submitted_email} "
                    f"({existing_pending.get('plan_name') or existing_pending.get('plan_code')}). "
                    f"Please wait for the platform team to approve it before submitting another one."
                ),
            )

    is_trial = bool(plan.get("is_trial")) or body.billing_cycle == "TRIAL"
    # Compute trial duration display
    trial_end_computed: Optional[str] = None
    trial_days_computed: Optional[int] = None
    if is_trial:
        # Prefer user-selected mode; else use plan's trial_config; else legacy plan.trial_days
        tc = plan.get("trial_config") or {}
        mode = body.trial_mode or tc.get("mode") or "days"
        if mode == "date_range":
            # Prefer client-supplied dates; else use SA-defined plan dates
            start = body.trial_start or tc.get("start_date")
            end = body.trial_end or tc.get("end_date")
            if start and end:
                trial_end_computed = end
                try:
                    s = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
                    e = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
                    trial_days_computed = max(1, (e - s).days)
                except Exception:
                    trial_days_computed = tc.get("days") or plan.get("trial_days") or 14
            else:
                # Missing dates — fall back to days
                trial_days_computed = tc.get("days") or plan.get("trial_days") or 14
                trial_end_computed = (datetime.now(timezone.utc) + timedelta(days=trial_days_computed)).isoformat()
        else:
            trial_days_computed = body.trial_days or tc.get("days") or plan.get("trial_days") or 14
            trial_end_computed = (datetime.now(timezone.utc) + timedelta(days=trial_days_computed)).isoformat()

    amount_inr = 0.0 if is_trial else float(
        plan.get("yearly_price") if body.billing_cycle == "YEARLY" else plan.get("monthly_price") or 0
    )

    reg_id = str(uuid.uuid4())
    doc = {
        "id": reg_id,
        "portal": body.portal,
        "plan_code": body.plan_code.upper(),
        "plan_name": plan.get("name"),
        "billing_cycle": body.billing_cycle,
        "is_trial": is_trial,
        "trial_mode": body.trial_mode or ("days" if is_trial else None),
        "trial_days": trial_days_computed,
        "trial_start": body.trial_start,
        "trial_end": trial_end_computed,
        "amount_inr": amount_inr,
        "currency": plan.get("currency", "INR"),
        "company_name": body.company_name,
        "contact_name": body.contact_name,
        "email": body.email,
        "phone": body.phone,
        "address": body.address,
        "gstin": body.gstin,
        "message": body.message,
        "payment_status": "not_required" if is_trial else "pending",
        "gateway_order_id": None,
        "gateway_payment_id": None,
        "status": "PENDING_APPROVAL" if is_trial else "PENDING_PAYMENT",
        "created_at": now_iso(),
    }
    await db.pending_registrations.insert_one(doc)
    logger.info(f"[iter29] Registration created id={reg_id} portal={body.portal} plan={body.plan_code} trial={is_trial}")

    # ── iter-55: instant email notifications (user: pending-approval · SA: approval request) ──
    try:
        base = (os.environ.get("APP_PUBLIC_URL") or "").rstrip("/")
        rows = _registration_detail_rows(doc)
        platform_cfg = await _get_smtp_config()
        user_rendered = render_notification_email(
            subject=f"Registration received — pending approval | TileSphere",
            kicker="Registration received",
            heading_html=f"Thanks {body.contact_name}, your request is in.",
            intro_html=(f"Your registration for <b>{body.company_name}</b> on the {body.portal.title()} portal "
                        f"is now <b>awaiting approval</b> from the TileSphere platform team. "
                        f"You'll receive your login credentials and portal link by email the moment it's approved."),
            rows=rows,
            note="No action is needed from you right now. This usually takes less than 24 hours.",
        )
        user_delivery = await _dispatch_rendered_email(platform_cfg, body.email, user_rendered)
        approve_url = f"{base}/admin/platform/registrations" if base else "/admin/platform/registrations"
        sa_rendered = render_notification_email(
            subject=f"⏳ Approval needed — {body.company_name} ({'Free trial' if is_trial else (plan.get('name') or body.plan_code)})",
            kicker="Action required",
            heading_html=f"<b>{body.company_name}</b> is waiting for your approval.",
            intro_html="A new registration was just submitted on TileSphere. Review the details below, then approve or reject it from the platform panel.",
            rows=rows,
            cta_label="Review & approve →", cta_url=approve_url,
        )
        sa_delivery = await _email_super_admins(sa_rendered)
        await db.pending_registrations.update_one({"id": reg_id}, {"$set": {
            "notify": {"user": user_delivery, "super_admins": sa_delivery, "notified_at": now_iso()}}})
    except Exception as _ne:
        logger.error(f"[iter-55] Registration notification emails failed for {reg_id}: {_ne}")

    return {
        "registration_id": reg_id,
        "status": doc["status"],
        "is_trial": is_trial,
        "amount_inr": amount_inr,
        "trial_days": trial_days_computed,
        "trial_end": trial_end_computed,
    }


class PublicPaymentCreateOrder(BaseModel):
    registration_id: str


@api.post("/public/register/payment/create-order")
async def public_payment_create_order(body: PublicPaymentCreateOrder):
    reg = await db.pending_registrations.find_one({"id": body.registration_id})
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found")
    if reg.get("is_trial"):
        raise HTTPException(status_code=400, detail="Free-trial registration does not require payment.")
    if reg.get("payment_status") == "confirmed":
        return {"ok": True, "provider": "already_paid",
                "order_id": reg.get("gateway_order_id"), "payment_id": reg.get("gateway_payment_id")}

    amount_paise = int(round((reg.get("amount_inr") or 0) * 100))
    gw = await _get_active_gateway()

    if gw["provider"] == "razorpay" and gw.get("razorpay_key_id") and gw.get("razorpay_key_secret"):
        try:
            import razorpay  # lazy import (may not be installed until admin turns it on)
            client = razorpay.Client(auth=(gw["razorpay_key_id"], gw["razorpay_key_secret"]))
            order = client.order.create({
                "amount": amount_paise, "currency": reg.get("currency", "INR"),
                "receipt": reg["id"][:40], "payment_capture": 1,
            })
            await db.pending_registrations.update_one(
                {"id": reg["id"]},
                {"$set": {"gateway_order_id": order["id"], "gateway_provider": "razorpay",
                          "payment_status": "initiated", "updated_at": now_iso()}})
            return {"ok": True, "provider": "razorpay", "key_id": gw["razorpay_key_id"],
                    "order_id": order["id"], "amount": amount_paise, "currency": reg.get("currency", "INR")}
        except Exception as e:
            logger.error(f"[iter29] Razorpay order create failed: {e}. Falling back to mock.")
            # fall through to mock

    # Mock provider — auto-generate a fake order id
    mock_order_id = f"order_mock_{secrets.token_urlsafe(8)}"
    await db.pending_registrations.update_one(
        {"id": reg["id"]},
        {"$set": {"gateway_order_id": mock_order_id, "gateway_provider": "mock",
                  "payment_status": "initiated", "updated_at": now_iso()}})
    return {"ok": True, "provider": "mock", "order_id": mock_order_id,
            "amount": amount_paise, "currency": reg.get("currency", "INR"),
            "message": "MOCK gateway active — call verify-payment with any signature to simulate success."}


class PublicPaymentVerify(BaseModel):
    registration_id: str
    razorpay_payment_id: Optional[str] = None
    razorpay_order_id: Optional[str] = None
    razorpay_signature: Optional[str] = None


@api.post("/public/register/payment/verify")
async def public_payment_verify(body: PublicPaymentVerify):
    reg = await db.pending_registrations.find_one({"id": body.registration_id})
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found")
    if reg.get("is_trial"):
        raise HTTPException(status_code=400, detail="Free-trial registration does not require payment.")

    gw = await _get_active_gateway()
    verified = False
    if gw["provider"] == "razorpay" and gw.get("razorpay_key_secret") and body.razorpay_signature:
        try:
            import razorpay
            client = razorpay.Client(auth=(gw["razorpay_key_id"], gw["razorpay_key_secret"]))
            client.utility.verify_payment_signature({
                "razorpay_order_id": body.razorpay_order_id or reg.get("gateway_order_id"),
                "razorpay_payment_id": body.razorpay_payment_id,
                "razorpay_signature": body.razorpay_signature,
            })
            verified = True
        except Exception as e:
            logger.error(f"[iter29] Razorpay signature verify failed: {e}")
            raise HTTPException(status_code=400, detail="Payment signature verification failed")
    else:
        # MOCK auto-success
        verified = True

    if verified:
        await db.pending_registrations.update_one(
            {"id": reg["id"]},
            {"$set": {"payment_status": "confirmed",
                      "gateway_payment_id": body.razorpay_payment_id or f"pay_mock_{secrets.token_urlsafe(8)}",
                      "status": "PENDING_APPROVAL",
                      "paid_at": now_iso(), "updated_at": now_iso()}})
        return {"ok": True, "status": "PENDING_APPROVAL"}
    raise HTTPException(status_code=400, detail="Payment could not be verified")


# ───────── Super Admin inbox for registrations ─────────
@api.get("/admin/pending-registrations")
async def admin_list_pending_regs(status: Optional[str] = None, _: dict = Depends(require_super_admin)):
    q: Dict[str, Any] = {}
    if status:
        q["status"] = status.upper()
    items = await db.pending_registrations.find(q).sort("created_at", -1).to_list(500)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/pending-registrations/{reg_id}/approve")
async def admin_approve_registration(reg_id: str, request: Request, user: dict = Depends(require_super_admin)):
    reg = await db.pending_registrations.find_one({"id": reg_id})
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found")
    if reg["status"] == "APPROVED":
        return {"ok": True, "already": True}
    if reg["status"] not in ("PENDING_APPROVAL",):
        raise HTTPException(status_code=400, detail=f"Cannot approve a {reg['status']} registration. Complete payment first.")

    # Provision tenant + Org Admin / Vendor Admin / Distributor user
    tenant_kind = {"ORGANIZATION": "org", "DISTRIBUTOR": "distributor", "VENDOR": "vendor"}[reg["portal"]]
    slug_base = re.sub(r"[^a-z0-9]+", "-", (reg.get("company_name") or "tenant").lower()).strip("-") or "tenant"
    slug = slug_base
    i = 1
    while await db.tenants.find_one({"slug": slug}):
        i += 1; slug = f"{slug_base}-{i}"

    tenant_id = str(uuid.uuid4())
    tenant_doc = {
        "id": tenant_id, "name": reg["company_name"], "slug": slug, "kind": tenant_kind,
        "status": "ACTIVE",
        "branding": {"company_name": reg["company_name"]},
        "contact_email": reg["email"], "contact_phone": reg.get("phone"),
        "created_at": now_iso(),
        "subscription": {
            "plan_code": reg["plan_code"], "billing_cycle": reg["billing_cycle"],
            "status": "TRIALING" if reg["is_trial"] else "ACTIVE",
            "current_period_ends": reg.get("trial_end") or (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        },
    }
    await db.tenants.insert_one(tenant_doc)

    # Create the primary admin user for the tenant with a temp password.
    # If the applicant's email already exists (e.g. Super Admin used their own email during
    # a test registration), do NOT crash — reassign the existing account to this tenant.
    admin_role = {"ORGANIZATION": "ORG_ADMIN", "DISTRIBUTOR": "DISTRIBUTOR", "VENDOR": "VENDOR_ADMIN"}[reg["portal"]]
    tmp_pass = f"TileSphere@{secrets.token_hex(3).upper()}"
    existing_user = await db.users.find_one({"email": reg["email"]})
    if existing_user:
        # SUPER_ADMIN accounts must not be silently reassigned — surface a clear error.
        if existing_user.get("role") == "SUPER_ADMIN":
            raise HTTPException(status_code=400,
                detail=f"The email {reg['email']} belongs to a Super Admin. Please ask the applicant to register with a different email.")
        # Otherwise re-bind: update role/tenant + reset password so the welcome message is valid.
        await db.users.update_one({"id": existing_user["id"]}, {"$set": {
            "full_name": reg.get("contact_name") or existing_user.get("full_name"),
            "phone": reg.get("phone") or existing_user.get("phone"),
            "role": admin_role, "tenant_id": tenant_id, "tenant_slug": slug,
            "password_hash": hash_password(tmp_pass), "account_status": "APPROVED",
            "must_change_password": True, "updated_at": now_iso(),
        }})
        logger.info(f"[iter31] Re-bound existing user {reg['email']} → tenant {slug} role {admin_role}")
    else:
        user_doc = {
            "id": str(uuid.uuid4()), "email": reg["email"], "full_name": reg["contact_name"],
            "phone": reg.get("phone"), "role": admin_role, "tenant_id": tenant_id, "tenant_slug": slug,
            "password_hash": hash_password(tmp_pass), "account_status": "APPROVED",
            "must_change_password": True, "created_at": now_iso(),
        }
        await db.users.insert_one(user_doc)

    # Compute the custom tenant URL for the welcome message.
    # Order of precedence: APP_PUBLIC_URL env (canonical) → Origin header → request scheme+host → hard fallback.
    role_slug = {"ORG_ADMIN": "org-admin", "DISTRIBUTOR": "distributor", "VENDOR_ADMIN": "vendor-admin"}[admin_role]
    base = (os.environ.get("APP_PUBLIC_URL")
            or request.headers.get("origin")
            or request.headers.get("referer", "").split("/admin")[0]
            or None)
    if not base:
        try:
            base = f"{request.url.scheme}://{request.url.hostname}"
        except Exception:
            base = "https://app.tilesphere.io"
    base = base.rstrip("/")
    custom_url = f"{base}/{slug}/{role_slug}/login"

    # Build a fully-branded welcome email (HTML + plaintext) via the shared template.
    rendered = render_welcome_email(
        contact_name=reg["contact_name"], company_name=reg["company_name"], portal=reg["portal"],
        plan_name=reg.get("plan_name") or reg["plan_code"],
        is_trial=bool(reg.get("is_trial")), trial_days=reg.get("trial_days"), trial_end=reg.get("trial_end"),
        login_url=custom_url, login_email=reg["email"], temp_password=tmp_pass,
    )

    # Try to send via SMTP if Super Admin has configured credentials; otherwise stay MOCKED.
    smtp_cfg = await _get_smtp_config()
    delivery: Dict[str, Any] = {"provider": "mock", "sent": False}
    if _smtp_ready(smtp_cfg):
        result = await send_via_smtp(
            smtp_host=smtp_cfg["smtp_host"], smtp_port=int(smtp_cfg.get("smtp_port", 587)),
            smtp_user=smtp_cfg["smtp_user"], smtp_password=smtp_cfg["smtp_password"],
            from_email=smtp_cfg["from_email"], from_name=smtp_cfg.get("from_name") or "TileSphere",
            to_email=reg["email"], subject=rendered["subject"],
            html=rendered["html"], text=rendered["text"],
            use_tls=bool(smtp_cfg.get("use_tls", True)),
        )
        delivery = {"provider": "smtp", "sent": bool(result.get("ok")),
                    "error": result.get("error"), "sent_at": now_iso() if result.get("ok") else None}

    # Persist the welcome_messages record with both the HTML + plaintext bodies.
    await db.welcome_messages.insert_one({
        "id": str(uuid.uuid4()),
        "tenant_id": tenant_id,
        "registration_id": reg_id,
        "channel_email": {
            "to": reg["email"],
            "subject": rendered["subject"],
            "body": rendered["text"],   # plain-text fallback (keeps existing UI copy/mailto flows working)
            "html": rendered["html"],   # NEW — branded HTML body
        },
        "channel_whatsapp": {"to": reg.get("phone"), "body": rendered["text"]},
        "custom_url": custom_url,
        "temp_password": tmp_pass,
        "delivery": delivery,
        "created_at": now_iso(),
    })

    await db.pending_registrations.update_one(
        {"id": reg_id},
        {"$set": {"status": "APPROVED", "approved_at": now_iso(), "approved_by": user["email"],
                  "provisioned_tenant_id": tenant_id, "custom_url": custom_url}})

    await log_audit(user, "registration.approve", "registration", reg_id,
                    new={"tenant_id": tenant_id, "portal": reg["portal"], "plan": reg["plan_code"],
                         "email_delivery": delivery.get("provider"), "email_sent": delivery.get("sent")},
                    request=request)

    # ── iter-55: approval-success confirmation to Super Admin(s) ──
    try:
        ok_rendered = render_notification_email(
            subject=f"✅ Approved — {reg['company_name']} is live on TileSphere",
            kicker="Approval successful",
            heading_html=f"<b>{reg['company_name']}</b> has been approved and provisioned.",
            intro_html=(f"The tenant portal is live and the welcome email with credentials "
                        f"{'was sent' if delivery.get('sent') else 'is queued in the Welcome inbox'} to the customer."),
            rows=_registration_detail_rows(reg) + [
                ("Portal URL", f'<a href="{custom_url}" style="color:#ea580c">{custom_url}</a>'),
                ("Login email", reg["email"]),
                ("Approved by", user["email"]),
            ],
            cta_label="Open tenant portal →", cta_url=custom_url,
        )
        await _email_super_admins(ok_rendered)
    except Exception as _ae:
        logger.error(f"[iter-55] Approval-success email failed for {reg_id}: {_ae}")

    return {"ok": True, "tenant_id": tenant_id, "tenant_slug": slug, "custom_url": custom_url,
            "user_email": reg["email"], "temp_password": tmp_pass, "email_delivery": delivery}


class RegRejectBody(BaseModel):
    reason: Optional[str] = None


@api.post("/admin/pending-registrations/{reg_id}/reject")
async def admin_reject_registration(reg_id: str, body: RegRejectBody, request: Request, user: dict = Depends(require_super_admin)):
    reg = await db.pending_registrations.find_one({"id": reg_id})
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found")
    await db.pending_registrations.update_one({"id": reg_id}, {"$set": {
        "status": "REJECTED", "rejected_at": now_iso(), "rejected_by": user["email"],
        "reject_reason": body.reason}})
    await log_audit(user, "registration.reject", "registration", reg_id, new={"reason": body.reason}, request=request)
    return {"ok": True}


class RegPatchBody(BaseModel):
    company_name: Optional[str] = None
    contact_name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    gstin: Optional[str] = None
    message: Optional[str] = None
    plan_code: Optional[str] = None


@api.patch("/admin/pending-registrations/{reg_id}")
async def admin_edit_registration(reg_id: str, body: RegPatchBody, request: Request, user: dict = Depends(require_super_admin)):
    """Super Admin edit basic contact details on a pending or approved registration.
    Does NOT alter the provisioned tenant — for account-level changes use the Org Users page.
    """
    reg = await db.pending_registrations.find_one({"id": reg_id})
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found")
    updates = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="No editable fields provided")
    updates["updated_at"] = now_iso()
    await db.pending_registrations.update_one({"id": reg_id}, {"$set": updates})
    await log_audit(user, "registration.edit", "registration", reg_id, new=updates, request=request)
    fresh = await db.pending_registrations.find_one({"id": reg_id})
    return sanitize_doc(fresh)


@api.delete("/admin/pending-registrations/{reg_id}")
async def admin_delete_registration(reg_id: str, request: Request, user: dict = Depends(require_super_admin)):
    """Super Admin HARD-DELETE a registration and everything it provisioned.
    Cascade includes:
      - the pending_registrations row
      - the provisioned tenant (if any) — from db.tenants
      - EVERY user attached to that tenant_id — from db.users
      - welcome_messages for the registration
      - login_attempts for the tenant's users (so email addresses can be re-registered)
      - team_members / sessions / api_keys scoped to that tenant if present
    A snapshot of what was deleted is written to db.deleted_registrations for the
    Super Admin's "Deleted" audit tab.
    """
    reg = await db.pending_registrations.find_one({"id": reg_id})
    if not reg:
        raise HTTPException(status_code=404, detail="Registration not found")

    tenant_id = reg.get("provisioned_tenant_id") or reg.get("tenant_id")
    admin_user_id = reg.get("provisioned_user_id") or reg.get("user_id")

    # Snapshot every user under the tenant before cascade delete
    user_docs = []
    admin_email = reg.get("email")
    if tenant_id:
        user_docs = await db.users.find({"tenant_id": tenant_id}).to_list(200)

    # Cascade
    deleted_counts = {"users": 0, "tenants": 0, "welcome_messages": 0,
                      "login_attempts": 0, "team_members": 0, "sessions": 0}
    if tenant_id:
        r1 = await db.users.delete_many({"tenant_id": tenant_id})
        deleted_counts["users"] = r1.deleted_count
        r2 = await db.tenants.delete_many({"id": tenant_id})
        deleted_counts["tenants"] = r2.deleted_count
        # optional collections — safe to attempt even if empty
        try:
            r5 = await db.team_members.delete_many({"tenant_id": tenant_id})
            deleted_counts["team_members"] = r5.deleted_count
        except Exception:
            pass
        try:
            r6 = await db.sessions.delete_many({"tenant_id": tenant_id})
            deleted_counts["sessions"] = r6.deleted_count
        except Exception:
            pass
    r3 = await db.welcome_messages.delete_many({"registration_id": reg_id})
    deleted_counts["welcome_messages"] = r3.deleted_count
    for u in user_docs:
        await db.login_attempts.delete_many({"identifier": f"email:{u.get('email')}"})
        deleted_counts["login_attempts"] += 1

    # Write the historical audit record
    snapshot = {
        "id": str(uuid.uuid4()),
        "registration_id": reg_id,
        "deleted_at": now_iso(),
        "deleted_by": user.get("email"),
        "company_name": reg.get("company_name"),
        "portal": reg.get("portal"),
        "plan_code": reg.get("plan_code"),
        "plan_name": reg.get("plan_name"),
        "email": admin_email,
        "contact_name": reg.get("contact_name"),
        "phone": reg.get("phone"),
        "tenant_id": tenant_id,
        "tenant_slug": reg.get("tenant_slug") or reg.get("provisioned_tenant_slug"),
        "admin_user_id": admin_user_id,
        "custom_url": reg.get("custom_url"),
        "status_at_deletion": reg.get("status"),
        "user_count": len(user_docs),
        "user_emails": [u.get("email") for u in user_docs],
        "cascade_counts": deleted_counts,
    }
    await db.deleted_registrations.insert_one(snapshot)

    # Finally, remove the registration row itself
    await db.pending_registrations.delete_one({"id": reg_id})
    await log_audit(user, "registration.hard_delete", "registration", reg_id, new=snapshot, request=request)

    return {
        "ok": True,
        "deleted_registration_id": reg_id,
        "cascade_counts": deleted_counts,
        "deleted_snapshot": sanitize_doc(snapshot),
    }


@api.get("/admin/deleted-registrations")
async def admin_list_deleted_registrations(user: dict = Depends(require_super_admin), limit: int = 200):
    """Recently purged tenants / registrations — snapshot audit for the SA console."""
    rows = await db.deleted_registrations.find({}).sort("deleted_at", -1).to_list(max(1, min(limit, 500)))
    return [sanitize_doc(r) for r in rows]


@api.get("/admin/tenants/{tenant_id}/users")
async def admin_tenant_users_drilldown(tenant_id: str, user: dict = Depends(require_super_admin)):
    """Super Admin: full team drill-down for a tenant.
    Returns:
      - tenant metadata
      - every user under the tenant grouped by role, with last_login and session count
      - hierarchy (admin → managers → executives) inferred from manager_id / created_by
    """
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    users = await db.users.find({"tenant_id": tenant_id}).sort("created_at", 1).to_list(1000)

    # Fetch each user's last login attempt and last audit event
    enriched = []
    for u in users:
        email = u.get("email")
        last_attempt = await db.login_attempts.find_one({"identifier": f"email:{email}"})
        last_audit = None
        try:
            last_audit = await db.audit_logs.find_one({"actor_email": email}, sort=[("created_at", -1)])
        except Exception:
            pass
        # Recent successful sign-ins from audit_logs
        try:
            recent = await db.audit_logs.find(
                {"actor_email": email, "action": {"$in": ["auth.login", "auth.login.success"]}}
            ).sort("created_at", -1).limit(5).to_list(5)
        except Exception:
            recent = []
        enriched.append({
            **sanitize_doc(u),
            "last_login_attempt": sanitize_doc(last_attempt) if last_attempt else None,
            "last_audit_action": (last_audit or {}).get("action"),
            "last_audit_at": (last_audit or {}).get("created_at"),
            "recent_logins": [{"at": r.get("created_at"), "ip": r.get("ip"), "ua": r.get("user_agent")} for r in recent],
        })

    # Group by role for display
    grouped: Dict[str, List[dict]] = {}
    for u in enriched:
        grouped.setdefault(u.get("role") or "UNKNOWN", []).append(u)

    return {
        "tenant": sanitize_doc(tenant),
        "total_users": len(enriched),
        "grouped_by_role": grouped,
        "users": enriched,
    }


# ───────── Super Admin: Welcome messages inbox (mocked email + WhatsApp queue) ─────────

# ═════════════════════════════════════════════════════════════════════════
# EMAIL / SMTP CONFIGURATION (Super Admin pastes creds → mails auto-send)
# ═════════════════════════════════════════════════════════════════════════
class SmtpConfig(BaseModel):
    enabled: bool = True
    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    from_email: Optional[str] = None
    from_name: str = "TileSphere"
    use_tls: bool = True


async def _get_smtp_config() -> Dict[str, Any]:
    cfg = await db.smtp_configs.find_one({"key": "active"}) or {}
    return cfg.get("value") or {}


def _smtp_ready(cfg: Dict[str, Any]) -> bool:
    return bool(cfg and cfg.get("enabled", True)
                and cfg.get("smtp_host") and cfg.get("smtp_user")
                and cfg.get("smtp_password") and cfg.get("from_email"))


# ═════════════════════════════════════════════════════════════════════════
# TENANT EMAIL CONNECTIONS (per-tenant Gmail — Super Admin managed)
# ═════════════════════════════════════════════════════════════════════════
GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 587
_ROLE_LOGIN_SLUGS = {"ORG_ADMIN": "org-admin", "DISTRIBUTOR": "distributor", "VENDOR_ADMIN": "vendor-admin"}


async def _smtp_cfg_for_tenant(tenant_id: Optional[str]) -> Dict[str, Any]:
    """Tenant's connected Gmail if available, else the platform default SMTP config."""
    if tenant_id:
        t = await db.tenant_email_configs.find_one({"tenant_id": tenant_id}) or {}
        if t.get("status") == "CONNECTED" and t.get("gmail_email") and t.get("gmail_app_password"):
            return {"enabled": True, "smtp_host": GMAIL_SMTP_HOST, "smtp_port": GMAIL_SMTP_PORT,
                    "smtp_user": t["gmail_email"], "smtp_password": t["gmail_app_password"],
                    "from_email": t["gmail_email"], "from_name": t.get("from_name") or "TileSphere",
                    "use_tls": True}
    return await _get_smtp_config()


async def _dispatch_rendered_email(cfg: Dict[str, Any], to_email: str, rendered: Dict[str, str]) -> Dict[str, Any]:
    if not to_email or not _smtp_ready(cfg):
        return {"provider": "mock", "sent": False, "error": "SMTP not configured"}
    result = await send_via_smtp(
        smtp_host=cfg["smtp_host"], smtp_port=int(cfg.get("smtp_port", 587)),
        smtp_user=cfg["smtp_user"], smtp_password=cfg["smtp_password"],
        from_email=cfg["from_email"], from_name=cfg.get("from_name") or "TileSphere",
        to_email=to_email, subject=rendered["subject"],
        html=rendered["html"], text=rendered["text"], use_tls=bool(cfg.get("use_tls", True)),
    )
    return {"provider": "smtp", "sent": bool(result.get("ok")), "error": result.get("error"),
            "sent_at": now_iso() if result.get("ok") else None}


async def _email_super_admins(rendered: Dict[str, str]) -> list:
    cfg = await _get_smtp_config()
    results = []
    async for sa in db.users.find({"role": "SUPER_ADMIN"}).limit(10):
        r = await _dispatch_rendered_email(cfg, sa.get("email"), rendered)
        results.append({"to": sa.get("email"), **r})
    return results


def _registration_detail_rows(reg: Dict[str, Any]) -> list:
    is_trial = bool(reg.get("is_trial"))
    return [
        ("Company", reg.get("company_name")),
        ("Contact", reg.get("contact_name")),
        ("Email", reg.get("email")),
        ("Phone", reg.get("phone")),
        ("Portal", (reg.get("portal") or "").title()),
        ("Plan", reg.get("plan_name") or reg.get("plan_code")),
        ("Billing", "Free trial" if is_trial else (reg.get("billing_cycle") or "").title()),
        ("Trial days", reg.get("trial_days") if is_trial else None),
        ("Amount", None if is_trial else f"₹{float(reg.get('amount_inr') or 0):,.0f}"),
    ]


@api.get("/admin/email-connections")
async def admin_list_email_connections(_: dict = Depends(require_super_admin)):
    tenants = await db.tenants.find({}).sort("created_at", -1).to_list(500)
    cfgs = {c["tenant_id"]: c for c in await db.tenant_email_configs.find({}).to_list(1000)}
    base = (os.environ.get("APP_PUBLIC_URL") or "").rstrip("/")
    out = []
    for t in tenants:
        admin_user = await db.users.find_one({"tenant_id": t["id"], "role": {"$in": list(_ROLE_LOGIN_SLUGS)}})
        role = (admin_user or {}).get("role")
        rslug = _ROLE_LOGIN_SLUGS.get(role, "org-admin")
        cfg = cfgs.get(t["id"], {})
        out.append({
            "tenant_id": t["id"], "company_name": t.get("name"), "slug": t.get("slug"),
            "kind": t.get("kind"), "plan_code": (t.get("subscription") or {}).get("plan_code"),
            "admin_email": (admin_user or {}).get("email"),
            "admin_name": (admin_user or {}).get("full_name"),
            "admin_role": role,
            "portal_url": f"{base}/{t.get('slug')}/{rslug}/login" if base else f"/{t.get('slug')}/{rslug}/login",
            "gmail_email": cfg.get("gmail_email"),
            "app_password_set": bool(cfg.get("gmail_app_password")),
            "from_name": cfg.get("from_name"),
            "status": cfg.get("status") or "NOT_CONFIGURED",
            "last_verified_at": cfg.get("last_verified_at"),
            "error": cfg.get("error"),
        })
    return out


class TenantEmailConfigBody(BaseModel):
    gmail_email: EmailStr
    gmail_app_password: Optional[str] = None
    from_name: Optional[str] = None


@api.put("/admin/email-connections/{tenant_id}")
async def admin_save_email_connection(tenant_id: str, body: TenantEmailConfigBody, request: Request,
                                      user: dict = Depends(require_super_admin)):
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    existing = await db.tenant_email_configs.find_one({"tenant_id": tenant_id}) or {}
    pw = (body.gmail_app_password or "").replace(" ", "").strip() or existing.get("gmail_app_password")
    upd = {"tenant_id": tenant_id, "gmail_email": body.gmail_email.lower(),
           "gmail_app_password": pw, "from_name": body.from_name or tenant.get("name"),
           "status": "SAVED", "error": None, "updated_at": now_iso(), "updated_by": user["email"]}
    await db.tenant_email_configs.update_one({"tenant_id": tenant_id}, {"$set": upd}, upsert=True)
    await log_audit(user, "email_connection.save", "tenant_email_config", tenant_id,
                    new={"gmail": upd["gmail_email"]}, request=request)
    return {"ok": True, "status": "SAVED", "app_password_set": bool(pw)}


@api.post("/admin/email-connections/{tenant_id}/connect")
async def admin_connect_email(tenant_id: str, request: Request, user: dict = Depends(require_super_admin)):
    """Live-verify the tenant's Gmail credentials against Google's SMTP servers."""
    cfg = await db.tenant_email_configs.find_one({"tenant_id": tenant_id}) or {}
    if not (cfg.get("gmail_email") and cfg.get("gmail_app_password")):
        raise HTTPException(status_code=400, detail="Save the Gmail address and App Password first.")
    error = None
    try:
        import aiosmtplib
        smtp = aiosmtplib.SMTP(hostname=GMAIL_SMTP_HOST, port=GMAIL_SMTP_PORT, start_tls=True, timeout=20)
        await smtp.connect()
        await smtp.login(cfg["gmail_email"], cfg["gmail_app_password"])
        await smtp.quit()
    except Exception as e:
        error = str(e)
    if error:
        await db.tenant_email_configs.update_one({"tenant_id": tenant_id},
            {"$set": {"status": "FAILED", "error": error, "last_verified_at": now_iso()}})
        raise HTTPException(status_code=400, detail=f"Gmail connection failed: {error}")
    await db.tenant_email_configs.update_one({"tenant_id": tenant_id},
        {"$set": {"status": "CONNECTED", "error": None, "last_verified_at": now_iso()}})
    await log_audit(user, "email_connection.connect", "tenant_email_config", tenant_id,
                    new={"gmail": cfg["gmail_email"], "status": "CONNECTED"}, request=request)
    return {"ok": True, "status": "CONNECTED", "verified_at": now_iso()}


class TenantEmailTestBody(BaseModel):
    to_email: Optional[EmailStr] = None


@api.post("/admin/email-connections/{tenant_id}/test")
async def admin_test_tenant_email(tenant_id: str, body: TenantEmailTestBody,
                                  user: dict = Depends(require_super_admin)):
    tenant = await db.tenants.find_one({"id": tenant_id})
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    cfg = await _smtp_cfg_for_tenant(tenant_id)
    tcfg = await db.tenant_email_configs.find_one({"tenant_id": tenant_id}) or {}
    if tcfg.get("status") != "CONNECTED":
        raise HTTPException(status_code=400, detail="Connect the Gmail account first.")
    to_email = body.to_email or tenant.get("contact_email") or user["email"]
    rendered = render_notification_email(
        subject=f"TileSphere — Gmail connection test for {tenant.get('name')}",
        kicker="Connection test",
        heading_html=f"Gmail is connected for <b>{tenant.get('name')}</b> 🎉",
        intro_html="This test message was sent through the tenant's own Gmail account. "
                   "All system emails for this tenant will now be delivered from this address.",
        rows=[("Tenant", tenant.get("name")), ("Sender", tcfg.get("gmail_email")),
              ("Verified", now_iso()[:16].replace("T", " ") + " UTC")],
    )
    result = await _dispatch_rendered_email(cfg, to_email, rendered)
    if not result.get("sent"):
        raise HTTPException(status_code=502, detail=f"Test send failed: {result.get('error')}")
    return {"ok": True, "to": to_email}


@api.delete("/admin/email-connections/{tenant_id}")
async def admin_delete_email_connection(tenant_id: str, request: Request, user: dict = Depends(require_super_admin)):
    res = await db.tenant_email_configs.delete_one({"tenant_id": tenant_id})
    await log_audit(user, "email_connection.delete", "tenant_email_config", tenant_id, request=request)
    return {"ok": True, "deleted": res.deleted_count}


@api.get("/admin/email-settings")
async def admin_get_email_settings(_: dict = Depends(require_super_admin)):
    cfg = await _get_smtp_config()
    out = {k: v for k, v in cfg.items() if k != "smtp_password"}
    out["smtp_password_set"] = bool(cfg.get("smtp_password"))
    out["ready"] = _smtp_ready(cfg)
    out.setdefault("smtp_port", 587)
    out.setdefault("from_name", "TileSphere")
    out.setdefault("use_tls", True)
    return out


@api.put("/admin/email-settings")
async def admin_put_email_settings(body: SmtpConfig, request: Request, user: dict = Depends(require_super_admin)):
    val = body.model_dump()
    existing = await _get_smtp_config()
    # Preserve saved password when the client leaves the field blank
    if not val.get("smtp_password"):
        val["smtp_password"] = existing.get("smtp_password")
    await db.smtp_configs.update_one({"key": "active"},
        {"$set": {"value": val, "updated_at": now_iso()}}, upsert=True)
    await log_audit(user, "email_settings.update", "config", "smtp",
                    new={"host": val.get("smtp_host"), "user": val.get("smtp_user"),
                         "from": val.get("from_email"), "enabled": val.get("enabled")},
                    request=request)
    return {"ok": True, "ready": _smtp_ready(val)}


class SmtpTestBody(BaseModel):
    to_email: EmailStr


@api.post("/admin/email-settings/test")
async def admin_test_email(body: SmtpTestBody, user: dict = Depends(require_super_admin)):
    cfg = await _get_smtp_config()
    if not _smtp_ready(cfg):
        raise HTTPException(status_code=400, detail="SMTP is not fully configured yet.")
    rendered = render_welcome_email(
        contact_name=user.get("full_name") or "there",
        company_name="TileSphere Test",
        portal="ORGANIZATION",
        plan_name="Delivery test",
        is_trial=False, trial_days=None, trial_end=None,
        login_url=(os.environ.get("APP_PUBLIC_URL") or "https://tilesphere.io") + "/login",
        login_email=body.to_email, temp_password="test-only-not-real",
    )
    rendered["subject"] = "TileSphere — SMTP test message"
    result = await send_via_smtp(
        smtp_host=cfg["smtp_host"], smtp_port=int(cfg.get("smtp_port", 587)),
        smtp_user=cfg["smtp_user"], smtp_password=cfg["smtp_password"],
        from_email=cfg["from_email"], from_name=cfg.get("from_name") or "TileSphere",
        to_email=body.to_email, subject=rendered["subject"],
        html=rendered["html"], text=rendered["text"], use_tls=bool(cfg.get("use_tls", True)),
    )
    if not result["ok"]:
        raise HTTPException(status_code=502, detail=f"SMTP send failed: {result.get('error')}")
    return {"ok": True, "to": body.to_email}


@api.post("/admin/welcome-messages/backfill-urls")
async def admin_backfill_welcome_urls(_: dict = Depends(require_super_admin)):
    """Rewrite any welcome_messages whose custom_url points at the internal cluster
    hostname (or contains 'emergentcf.cloud') to use APP_PUBLIC_URL. Idempotent."""
    base = (os.environ.get("APP_PUBLIC_URL") or "").rstrip("/")
    if not base:
        raise HTTPException(status_code=400, detail="APP_PUBLIC_URL is not set on the backend.")
    # Match legacy hosts (emergentcf.cloud) or messages with a missing custom_url
    query = {"$or": [
        {"custom_url": {"$regex": "emergentcf\\.cloud"}},
        {"custom_url": {"$in": [None, ""]}},
    ]}
    docs = await db.welcome_messages.find(query).to_list(2000)
    updated = 0
    for m in docs:
        old = m.get("custom_url") or ""
        # Extract the path (/<slug>/<role>/login) from the old URL when present,
        # otherwise rebuild from the tenant record.
        path = None
        if old:
            try:
                from urllib.parse import urlparse
                path = urlparse(old).path
            except Exception:
                path = None
        if not path:
            tenant = await db.tenants.find_one({"id": m.get("tenant_id")}) or {}
            slug = tenant.get("slug")
            if not slug:
                continue
            # Guess role slug from primary user
            u = await db.users.find_one({"tenant_id": m.get("tenant_id")})
            role_slug = {"ORG_ADMIN": "org-admin", "DISTRIBUTOR": "distributor",
                         "VENDOR_ADMIN": "vendor-admin"}.get((u or {}).get("role"), "org-admin")
            path = f"/{slug}/{role_slug}/login"
        new_url = f"{base}{path}"
        # Also refresh the body's login line so mailto/WhatsApp shortcuts pick the fixed URL.
        new_body = None
        ce = m.get("channel_email") or {}
        if ce.get("body"):
            body = ce["body"]
            # Replace any http(s)://…/emergentcf.cloud… URL with the corrected one on the same line
            import re as _re
            body = _re.sub(r"https?://[^\s]*emergentcf\.cloud[^\s]*", new_url, body)
            new_body = body
        upd: Dict[str, Any] = {"custom_url": new_url, "backfilled_at": now_iso()}
        if new_body:
            upd["channel_email.body"] = new_body
            upd["channel_whatsapp.body"] = new_body
        await db.welcome_messages.update_one({"id": m["id"]}, {"$set": upd})
        # Also fix the pending_registrations doc that produced this welcome so future re-lookups stay in sync.
        if m.get("registration_id"):
            await db.pending_registrations.update_one(
                {"id": m["registration_id"]}, {"$set": {"custom_url": new_url}})
        updated += 1
    return {"ok": True, "scanned": len(docs), "updated": updated, "app_public_url": base}


@api.get("/admin/welcome-messages")
async def admin_list_welcome_messages(tenant_id: Optional[str] = None,
                                       registration_id: Optional[str] = None,
                                       _: dict = Depends(require_super_admin)):
    q: Dict[str, Any] = {}
    if tenant_id: q["tenant_id"] = tenant_id
    if registration_id: q["registration_id"] = registration_id
    items = await db.welcome_messages.find(q).sort("created_at", -1).to_list(200)
    return [sanitize_doc(i) for i in items]


@api.post("/admin/welcome-messages/{msg_id}/resend")
async def admin_resend_welcome_message(msg_id: str, request: Request, user: dict = Depends(require_super_admin)):
    msg = await db.welcome_messages.find_one({"id": msg_id})
    if not msg:
        raise HTTPException(status_code=404, detail="Welcome message not found")

    # If SMTP is configured, actually re-send the branded HTML now.
    smtp_cfg = await _smtp_cfg_for_tenant(msg.get("tenant_id"))
    delivery: Dict[str, Any] = {"provider": "mock", "sent": False}
    if _smtp_ready(smtp_cfg):
        ce = msg.get("channel_email") or {}
        result = await send_via_smtp(
            smtp_host=smtp_cfg["smtp_host"], smtp_port=int(smtp_cfg.get("smtp_port", 587)),
            smtp_user=smtp_cfg["smtp_user"], smtp_password=smtp_cfg["smtp_password"],
            from_email=smtp_cfg["from_email"], from_name=smtp_cfg.get("from_name") or "TileSphere",
            to_email=ce.get("to"), subject=ce.get("subject") or "Welcome to TileSphere",
            html=ce.get("html") or f"<pre>{ce.get('body','')}</pre>",
            text=ce.get("body") or "",
            use_tls=bool(smtp_cfg.get("use_tls", True)),
        )
        delivery = {"provider": "smtp", "sent": bool(result.get("ok")),
                    "error": result.get("error"), "sent_at": now_iso() if result.get("ok") else None}

    await db.welcome_messages.update_one({"id": msg_id}, {
        "$inc": {"resend_count": 1},
        "$set": {"resent_at": now_iso(), "resent_by": user["email"], "last_delivery": delivery},
    })
    await log_audit(user, "welcome_message.resend", "welcome_message", msg_id,
                    new={"tenant_id": msg.get("tenant_id"), "to": (msg.get("channel_email") or {}).get("to"),
                         "provider": delivery.get("provider"), "sent": delivery.get("sent")},
                    request=request)
    fresh = await db.welcome_messages.find_one({"id": msg_id})
    return {"ok": True, "resend_count": (fresh or {}).get("resend_count", 1), "delivery": delivery}


# Final router registration — must be after every @api.* decorator above.
app.include_router(api)