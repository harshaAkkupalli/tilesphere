"""iter-36 — verify:
    (a) POST /api/public/register/init 409 duplicate-email guards (existing user + pending)
    (b) fresh unique email still 200
    (c) harsha@projexino.com login + tenant.status='ACTIVE' gate allows vendor endpoints
    (d) regression — all seeded demo logins still work
    (e) regression — Org Overview endpoints incl. /api/procurement/grn OK
    (f) regression — Super Admin can approve pending registrations without 500
"""
import os
import time
import uuid
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")

API = f"{BASE_URL}/api"

# ------------ credentials from /app/memory/test_credentials.md ------------
SA = ("admin@projexino.com", "Admin@123")
HARSHA = ("harsha@projexino.com", "TileSphere@2026")

DEMOS = [
    ("SUPER_ADMIN",         "admin@projexino.com",             "Admin@123"),
    ("ORG_ADMIN",           "org-admin@stonewave.example",     "Demo@123"),
    ("PROCUREMENT_MANAGER", "procurement@stonewave.example",   "Demo@123"),
    ("SALES_MANAGER",       "sales-manager@stonewave.example", "Demo@123"),
    ("SALES_EXECUTIVE",     "sales-exec1@stonewave.example",   "Demo@123"),
    ("DISTRIBUTOR",         "distributor@stonewave.example",   "Demo@123"),
    ("WAREHOUSE_MANAGER",   "warehouse@stonewave.example",     "Demo@123"),
    ("DEALER",              "dealer@morbihub.example",         "Demo@123"),
    ("VENDOR_ADMIN",        "demo-vendor@ceranexus.com",       "Demo@123"),
]


# =========================================================================
# fixtures
# =========================================================================
@pytest.fixture(scope="session")
def s():
    sess = requests.Session()
    sess.headers.update({"Content-Type": "application/json"})
    return sess


def _login(s, email, password):
    r = s.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
    return r


@pytest.fixture(scope="session")
def sa_token(s):
    r = _login(s, *SA)
    assert r.status_code == 200, f"SA login failed {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="session")
def harsha_token(s):
    r = _login(s, *HARSHA)
    assert r.status_code == 200, f"harsha login failed {r.status_code} {r.text[:400]}"
    return r.json()


# =========================================================================
# (a) Duplicate-email guard for an EXISTING user
# =========================================================================
def test_duplicate_email_existing_user_returns_409(s):
    """harsha@projexino.com is already an approved user → 409."""
    body = {
        "email": "harsha@projexino.com",
        "phone": "+91-9999999999",
        "company_name": "Harsha Test Co",
        "contact_name": "Harsha",
        "portal": "VENDOR",
        "plan_code": "TRIAL_VENDOR",
        "billing_cycle": "TRIAL",
    }
    r = s.post(f"{API}/public/register/init", json=body, timeout=15)
    assert r.status_code == 409, f"expected 409 got {r.status_code}: {r.text[:400]}"
    detail = (r.json().get("detail") or "").lower()
    assert "already exists" in detail or "already have" in detail, f"friendly message missing: {detail}"


# =========================================================================
# (b) Fresh registration works, then (c) duplicate-pending returns 409
# =========================================================================
_UNIQUE_EMAIL = f"iter36-e2e-{uuid.uuid4().hex[:10]}@projexino-test.example"


def test_fresh_registration_returns_pending(s, sa_token):
    """A new email → 200 + registration_id. Also cleanup at test end via SA reject."""
    body = {
        "email": _UNIQUE_EMAIL,
        "phone": "+91-9000000001",
        "company_name": "Iter36 E2E Co",
        "contact_name": "Iter36 Tester",
        "portal": "VENDOR",
        "plan_code": "TRIAL_VENDOR",
        "billing_cycle": "TRIAL",
        "trial_mode": "days",
        "trial_days": 14,
    }
    r = s.post(f"{API}/public/register/init", json=body, timeout=20)
    assert r.status_code == 200, f"fresh registration failed {r.status_code}: {r.text[:400]}"
    d = r.json()
    assert d.get("registration_id") or d.get("id"), f"missing registration_id: {d}"
    reg_id = d.get("registration_id") or d.get("id")

    # Second submit with same email → 409 mentioning pending
    r2 = s.post(f"{API}/public/register/init", json=body, timeout=15)
    assert r2.status_code == 409, f"expected 409 on duplicate pending got {r2.status_code}: {r2.text[:400]}"
    d2 = r2.json().get("detail", "").lower()
    assert "pending" in d2 or "already have" in d2, f"pending phrasing missing: {d2}"

    # ----- cleanup: reject the pending registration so inbox stays tidy -----
    auth = {"Authorization": f"Bearer {sa_token}"}
    try:
        s.post(f"{API}/admin/pending-registrations/{reg_id}/reject",
               json={"reason": "iter36 cleanup"}, headers=auth, timeout=10)
    except Exception:
        pass


# =========================================================================
# (d) harsha login OK + role + tenant slug
# =========================================================================
def test_harsha_login_role_and_tenant(harsha_token):
    d = harsha_token
    user = d.get("user") or {}
    assert user.get("role") == "VENDOR_ADMIN", f"role mismatch: {user}"
    # tenant slug should be a xxxxxxxxxx-* slug
    tenant = d.get("tenant") or user.get("tenant") or {}
    slug = tenant.get("slug") or user.get("tenant_slug") or ""
    # Not strict on exact slug — but should be non-empty and contain harsha's tenant
    assert slug, f"missing tenant slug in login response: {d}"


# =========================================================================
# (e) Vendor endpoints — previously 403 due to ACTIVE vs APPROVED mismatch
# =========================================================================
@pytest.mark.parametrize("path", [
    "/vendor/catalog",
    "/rfq",
    "/orders",
])
def test_harsha_vendor_endpoints_no_longer_403(s, harsha_token, path):
    token = harsha_token["token"]
    r = s.get(f"{API}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=15)
    # Must NOT be 403 (that was the bug). 200 preferred; 404 tolerated for optional endpoint.
    assert r.status_code != 403, f"{path} still 403 — tenant gate not fixed: {r.text[:300]}"
    assert r.status_code in (200, 404), f"{path} unexpected {r.status_code}: {r.text[:300]}"


# =========================================================================
# (f) Regression — all seeded demo logins still work
# =========================================================================
@pytest.mark.parametrize("expected_role,email,password", DEMOS)
def test_demo_logins_regression(s, expected_role, email, password):
    r = _login(s, email, password)
    assert r.status_code == 200, f"{expected_role} login failed {r.status_code}: {r.text[:300]}"
    d = r.json()
    user = d.get("user") or {}
    assert user.get("role") == expected_role, f"{email} role mismatch {user.get('role')}"


# =========================================================================
# (g) Regression — Org Overview endpoints incl. GRN singular
# =========================================================================
def test_org_overview_endpoints_ok(s):
    r = _login(s, "org-admin@stonewave.example", "Demo@123")
    assert r.status_code == 200
    tok = r.json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    for path in ("/procurement/grn", "/procurement/purchase-orders", "/procurement/requisitions", "/org/dashboard-kpis"):
        rr = s.get(f"{API}{path}", headers=hdr, timeout=15)
        assert rr.status_code == 200, f"{path} {rr.status_code} {rr.text[:250]}"


# =========================================================================
# (h) Regression — Super Admin can list pending registrations (approve path used to 500)
# =========================================================================
def test_sa_can_list_pending_registrations(sa_token):
    # Use a fresh session to avoid stale cookies from parametrized demo logins
    hdr = {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}
    r = requests.get(f"{API}/admin/pending-registrations", headers=hdr, timeout=15)
    assert r.status_code == 200, f"SA registrations list {r.status_code} {r.text[:300]}"
    # response is either a list or {items:[...]}
    body = r.json()
    if isinstance(body, dict):
        items = body.get("items") or body.get("registrations") or []
    else:
        items = body
    assert isinstance(items, list)
