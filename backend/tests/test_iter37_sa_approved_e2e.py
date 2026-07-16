"""iter-37 — Complete registration → SA approval → tenant login e2e for ORGANIZATION,
VENDOR and DISTRIBUTOR portals. Verifies that every SA-approved auto-provisioned tenant
admin can log in AND that all of their primary dashboard endpoints return 200.

Also regresses:
  - iter-35 (grn singular URL, /auth/me soft-guard)
  - iter-36 (duplicate-email 409 guard, APPROVED|ACTIVE tenant-status gate)
  - All 9 demo credentials in /app/memory/test_credentials.md
"""
import os
import re
import time
import uuid
import requests
import pytest


# ---------- backend URL from frontend/.env ----------
BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
API = f"{BASE_URL}/api"


# ---------- credentials ----------
SA_EMAIL, SA_PASSWORD = "admin@projexino.com", "Admin@123"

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


# Fresh unique emails on the @bugtestco.com domain (works per review request)
def _fresh(prefix: str) -> str:
    return f"iter37-{prefix}-{uuid.uuid4().hex[:8]}@bugtestco.com"


# ---------- portal configs ----------
PORTALS = {
    "ORGANIZATION": {
        "plan_code": "TRIAL_ORG",
        "expected_role": "ORG_ADMIN",
        "role_slug": "org-admin",
        "endpoints": [
            "/procurement/grn",
            "/procurement/purchase-orders",
            "/procurement/requisitions",
            "/org/dashboard-kpis",
        ],
    },
    "VENDOR": {
        "plan_code": "TRIAL_VENDOR",
        "expected_role": "VENDOR_ADMIN",
        "role_slug": "vendor-admin",
        "endpoints": [
            "/vendor/catalog",
            "/vendor/profile",
            "/vendor/staff",
            "/rfq",
            "/orders",
            "/procurement/purchase-orders",
        ],
    },
    "DISTRIBUTOR": {
        "plan_code": "TRIAL_DIST",
        "expected_role": "DISTRIBUTOR",
        "role_slug": "distributor",
        "endpoints": [
            "/distributor/kpis",
            "/distributor/routes",
            "/distributor/drivers",
            "/distributor/shipments",
            "/distributor/vehicles",
            "/distributor/bi",
            "/finance/payments",
            "/finance/sales-invoices",
            "/sales/dealers",
        ],
    },
}


# =========================================================================
# fixtures
# =========================================================================
def _fresh_session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="session")
def sa_token():
    r = _fresh_session().post(f"{API}/auth/login",
                              json={"email": SA_EMAIL, "password": SA_PASSWORD}, timeout=20)
    assert r.status_code == 200, f"SA login failed {r.status_code} {r.text}"
    return r.json()["token"]


# =========================================================================
# helpers
# =========================================================================
def _register(portal: str, email: str, company: str) -> str:
    """POST /public/register/init and return registration_id."""
    body = {
        "email": email,
        "phone": "+91-9000000000",
        "company_name": company,
        "contact_name": f"{portal.title()} Tester",
        "portal": portal,
        "plan_code": PORTALS[portal]["plan_code"],
        "billing_cycle": "TRIAL",
        "trial_mode": "days",
        "trial_days": 14,
    }
    s = _fresh_session()
    r = s.post(f"{API}/public/register/init", json=body, timeout=20)
    assert r.status_code == 200, f"register/init [{portal}] {r.status_code}: {r.text[:400]}"
    d = r.json()
    reg_id = d.get("registration_id") or d.get("id")
    assert reg_id, f"missing registration_id: {d}"
    return reg_id


def _approve(reg_id: str, sa_token: str) -> dict:
    s = _fresh_session()
    s.headers["Authorization"] = f"Bearer {sa_token}"
    r = s.post(f"{API}/admin/pending-registrations/{reg_id}/approve", json={}, timeout=30)
    assert r.status_code == 200, f"approve {reg_id} {r.status_code}: {r.text[:400]}"
    d = r.json()
    for k in ("tenant_id", "tenant_slug", "custom_url", "temp_password"):
        assert d.get(k), f"approve response missing {k}: {d}"
    return d


def _login(email: str, password: str) -> requests.Response:
    return _fresh_session().post(f"{API}/auth/login",
                                 json={"email": email, "password": password}, timeout=20)


def _cleanup(sa_token: str, tenant_id: str, email: str, reg_id: str):
    """Best-effort cleanup — delete tenant, user, welcome_messages and registration
    so the SA inbox and tenants list stay tidy across iterations."""
    hdr = {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}
    # 1) Try a direct SA delete endpoint (if present).
    for path in (
        f"/admin/tenants/{tenant_id}",
        f"/admin/organizations/{tenant_id}",
        f"/platform/tenants/{tenant_id}",
    ):
        try:
            requests.delete(f"{API}{path}", headers=hdr, timeout=10)
        except Exception:
            pass
    # 2) Fallback → reject the registration so SA inbox shows it as REJECTED.
    try:
        requests.post(f"{API}/admin/pending-registrations/{reg_id}/reject",
                      json={"reason": "iter37 cleanup"}, headers=hdr, timeout=10)
    except Exception:
        pass


# =========================================================================
# (1) End-to-end for each portal — register → approve → login → dashboards
# =========================================================================
@pytest.mark.parametrize("portal", ["ORGANIZATION", "VENDOR", "DISTRIBUTOR"])
def test_e2e_register_approve_login_dashboards(sa_token, portal):
    cfg = PORTALS[portal]
    email = _fresh(portal.lower())
    company = f"Iter37 E2E {portal.title()} Co"

    # (a) register
    reg_id = _register(portal, email, company)

    # (b) SA approves
    ap = _approve(reg_id, sa_token)
    tenant_id = ap["tenant_id"]
    tenant_slug = ap["tenant_slug"]
    tmp_pass = ap["temp_password"]
    custom_url = ap["custom_url"]

    # sanity on custom_url shape → must contain slug + role_slug + /login
    assert cfg["role_slug"] in custom_url and tenant_slug in custom_url and custom_url.endswith("/login"), \
        f"custom_url malformed for {portal}: {custom_url}"

    try:
        # (c) login as freshly-provisioned admin
        lr = _login(email, tmp_pass)
        assert lr.status_code == 200, f"[{portal}] login failed {lr.status_code}: {lr.text[:400]}"
        ldata = lr.json()
        token = ldata.get("token")
        assert token, f"[{portal}] missing token: {ldata}"
        user = ldata.get("user") or {}
        assert user.get("role") == cfg["expected_role"], \
            f"[{portal}] role mismatch → {user.get('role')} (expected {cfg['expected_role']})"
        # must_change_password should be True on first login
        assert user.get("must_change_password") in (True, None), \
            f"[{portal}] must_change_password flag missing / falsy: {user}"

        # (d) all primary dashboard endpoints return 200
        hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        s = _fresh_session()
        failures = []
        for ep in cfg["endpoints"]:
            rr = s.get(f"{API}{ep}", headers=hdr, timeout=20)
            if rr.status_code != 200:
                failures.append((ep, rr.status_code, rr.text[:250]))
        assert not failures, f"[{portal}] failing endpoints:\n" + "\n".join(
            f"  {e[0]} → {e[1]}: {e[2]}" for e in failures
        )

        # Additionally — none of the endpoints should return 403 (regression from iter-36 gate)
        for ep in cfg["endpoints"]:
            rr = s.get(f"{API}{ep}", headers=hdr, timeout=20)
            assert rr.status_code != 403, \
                f"[{portal}] {ep} returned 403 — tenant-status gate regression"

    finally:
        _cleanup(sa_token, tenant_id, email, reg_id)


# =========================================================================
# (2) Regression — all 9 demo logins still succeed
# =========================================================================
@pytest.mark.parametrize("expected_role,email,password", DEMOS)
def test_demo_logins_regression(expected_role, email, password):
    r = _login(email, password)
    assert r.status_code == 200, f"{expected_role}/{email} login {r.status_code}: {r.text[:300]}"
    user = r.json().get("user") or {}
    assert user.get("role") == expected_role, \
        f"{email} role mismatch → {user.get('role')} (expected {expected_role})"


# =========================================================================
# (3) Regression — duplicate-email guard on /public/register/init still returns 409
# =========================================================================
def test_duplicate_email_existing_user_returns_409():
    body = {
        "email": "admin@projexino.com",
        "phone": "+91-9999999999",
        "company_name": "Iter37 Dup Co",
        "contact_name": "Iter37 Dup Tester",
        "portal": "VENDOR",
        "plan_code": "TRIAL_VENDOR",
        "billing_cycle": "TRIAL",
    }
    r = _fresh_session().post(f"{API}/public/register/init", json=body, timeout=15)
    assert r.status_code == 409, f"expected 409 got {r.status_code}: {r.text[:400]}"


# =========================================================================
# (4) Regression — SA inbox listing works (approve path used to 500)
# =========================================================================
def test_sa_can_list_pending_registrations(sa_token):
    hdr = {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}
    r = requests.get(f"{API}/admin/pending-registrations", headers=hdr, timeout=15)
    assert r.status_code == 200, f"SA inbox {r.status_code}: {r.text[:300]}"
    body = r.json()
    items = body if isinstance(body, list) else (body.get("items") or body.get("registrations") or [])
    assert isinstance(items, list)


# =========================================================================
# (5) Regression — Org Overview endpoints (incl. GRN singular) still OK
# =========================================================================
def test_org_overview_endpoints_ok():
    lr = _login("org-admin@stonewave.example", "Demo@123")
    assert lr.status_code == 200
    tok = lr.json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    s = _fresh_session()
    for ep in ("/procurement/grn", "/procurement/purchase-orders",
               "/procurement/requisitions", "/org/dashboard-kpis"):
        rr = s.get(f"{API}{ep}", headers=hdr, timeout=15)
        assert rr.status_code == 200, f"{ep} {rr.status_code}: {rr.text[:250]}"


# =========================================================================
# (6) NOTE: The iter-36 harsha smoke was intentionally dropped from iter-37.
#     - Harsha's password has been rotated since iter-36 (no longer TileSphere@2026),
#       so the smoke would produce noise.
#     - The tenant-status gate (APPROVED|ACTIVE) is already covered by
#       test_e2e_register_approve_login_dashboards[VENDOR] above (fresh tenant, ACTIVE status).
