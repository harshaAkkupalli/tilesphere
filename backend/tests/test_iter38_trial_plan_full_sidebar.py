"""iter-38 — TRIAL_ORG (and other trial plans) must resolve to enterprise-tier
module/role access in /api/org/effective-plan.

Bug: freshly SA-approved Org Admins on a TRIAL_ORG subscription were seeing only
6 governance sidebar items because _build_effective_plan returned enabled_modules=[]
and enabled_roles=[] for plan_code=='TRIAL_ORG'.

Fix (server.py:8285-8290): plan_key is upgraded to 'enterprise' when the plan
document has is_trial=True OR the plan_code starts with 'trial'.

Also regresses:
  - ENTERPRISE plan (org-admin@stonewave.example) still gets the same 11-module
    / 28-role payload (unchanged behaviour).
  - iter-35/36/37: all 9 demo logins still succeed; duplicate-email guard 409;
    tenant-status gate accepts both APPROVED and ACTIVE; /procurement/grn URL.
"""

import os
import uuid
import requests
import pytest


# ---------- backend URL ----------
BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
API = f"{BASE_URL}/api"


# ---------- credentials ----------
SA_EMAIL, SA_PASSWORD = "admin@projexino.com", "Admin@123"
TRIAL_ORG_ADMIN = ("haaharshavardhan85@gmail.com", "Demo@123")
DEMO_ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")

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

EXPECTED_MODULES = {
    "admin", "audit", "dispatch", "finance", "items",
    "production", "purchase", "qc", "sales", "store", "warehouse",
}
EXPECTED_ROLE_MIN = {
    "ORG_ADMIN", "SALES_MARKETING_MANAGER", "SALES_EXECUTIVE",
    "PRODUCTION_MANAGER", "LAB", "QC_QA", "WAREHOUSE_MANAGER",
    "PURCHASE_MANAGER", "FINANCE_MANAGER", "DISPATCH_MANAGER",
}


# ---------- helpers ----------
def _session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _login(email, password):
    return _session().post(f"{API}/auth/login",
                           json={"email": email, "password": password}, timeout=20)


def _token(email, password):
    r = _login(email, password)
    assert r.status_code == 200, f"login {email} → {r.status_code}: {r.text[:300]}"
    return r.json()["token"]


def _effective_plan(token):
    r = _session().get(f"{API}/org/effective-plan",
                       headers={"Authorization": f"Bearer {token}"}, timeout=20)
    assert r.status_code == 200, f"effective-plan {r.status_code}: {r.text[:300]}"
    return r.json()


# =========================================================================
# (1) iter-38 core — TRIAL_ORG effective-plan returns full enterprise-tier payload
# =========================================================================
def test_trial_org_effective_plan_full_payload():
    tok = _token(*TRIAL_ORG_ADMIN)
    plan = _effective_plan(tok)

    # plan_code and name
    assert plan.get("plan_code") == "TRIAL_ORG", f"plan_code: {plan.get('plan_code')}"
    assert plan.get("plan_name") == "Organization · Free trial", \
        f"plan_name: {plan.get('plan_name')}"

    # modules — must contain all 11 expected modules
    mods = set(plan.get("enabled_modules") or [])
    missing_mods = EXPECTED_MODULES - mods
    assert not missing_mods, f"missing modules: {missing_mods} (got {sorted(mods)})"
    assert len(mods) >= 11, f"modules count {len(mods)} < 11 (got {sorted(mods)})"

    # roles — must contain at least the key manager roles and 25+ entries
    roles = plan.get("enabled_roles") or []
    assert isinstance(roles, list)
    assert len(roles) >= 25, f"role count {len(roles)} < 25"
    role_codes = {r["code"] for r in roles}
    missing_roles = EXPECTED_ROLE_MIN - role_codes
    assert not missing_roles, f"missing roles: {missing_roles}"
    # every enabled role must have max > 0
    zero_max = [r["code"] for r in roles if int(r.get("max") or 0) <= 0]
    assert not zero_max, f"roles with max<=0: {zero_max}"


# =========================================================================
# (2) Regression — ENTERPRISE demo Org Admin returns SAME payload shape
# =========================================================================
def test_enterprise_org_effective_plan_unchanged():
    tok = _token(*DEMO_ORG_ADMIN)
    plan = _effective_plan(tok)

    assert plan.get("plan_code") == "ENTERPRISE"
    mods = set(plan.get("enabled_modules") or [])
    # Enterprise must still contain the full 11 modules
    missing = EXPECTED_MODULES - mods
    assert not missing, f"ENTERPRISE missing modules: {missing}"
    assert len(mods) >= 11, f"ENTERPRISE modules count {len(mods)} < 11"

    roles = plan.get("enabled_roles") or []
    assert len(roles) >= 25, f"ENTERPRISE role count {len(roles)} < 25"


# =========================================================================
# (3) Fresh SA-approved TRIAL_ORG registration also gets the full sidebar
# =========================================================================
@pytest.fixture(scope="session")
def sa_token():
    return _token(SA_EMAIL, SA_PASSWORD)


def test_fresh_sa_approved_trial_org_gets_full_sidebar(sa_token):
    email = f"iter38-org-{uuid.uuid4().hex[:8]}@bugtestco.com"
    body = {
        "email": email,
        "phone": "+91-9000000000",
        "company_name": "Iter38 Trial Sidebar Co",
        "contact_name": "Iter38 Tester",
        "portal": "ORGANIZATION",
        "plan_code": "TRIAL_ORG",
        "billing_cycle": "TRIAL",
        "trial_mode": "days",
        "trial_days": 14,
    }
    s = _session()
    r = s.post(f"{API}/public/register/init", json=body, timeout=20)
    assert r.status_code == 200, f"register {r.status_code}: {r.text[:300]}"
    reg_id = r.json().get("registration_id") or r.json().get("id")
    assert reg_id

    # SA approve
    hdr = {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}
    ar = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                       json={}, headers=hdr, timeout=30)
    assert ar.status_code == 200, f"approve {ar.status_code}: {ar.text[:300]}"
    ap = ar.json()
    tmp_pass = ap["temp_password"]
    tenant_id = ap["tenant_id"]

    try:
        # login as the fresh tenant admin
        tok = _token(email, tmp_pass)
        plan = _effective_plan(tok)

        assert plan.get("plan_code") == "TRIAL_ORG"
        mods = set(plan.get("enabled_modules") or [])
        missing = EXPECTED_MODULES - mods
        assert not missing, f"fresh TRIAL_ORG missing modules: {missing}"
        assert len(mods) >= 11, f"fresh TRIAL_ORG modules count {len(mods)} < 11"
        assert len(plan.get("enabled_roles") or []) >= 25
    finally:
        # cleanup — reject or delete
        try:
            requests.post(f"{API}/admin/pending-registrations/{reg_id}/reject",
                          json={"reason": "iter38 cleanup"}, headers=hdr, timeout=10)
        except Exception:
            pass
        for path in (f"/admin/tenants/{tenant_id}", f"/platform/tenants/{tenant_id}"):
            try:
                requests.delete(f"{API}{path}", headers=hdr, timeout=10)
            except Exception:
                pass


# =========================================================================
# (4) Regression — all 9 demo logins still work
# =========================================================================
@pytest.mark.parametrize("expected_role,email,password", DEMOS)
def test_demo_logins_regression(expected_role, email, password):
    r = _login(email, password)
    assert r.status_code == 200, f"{email} login {r.status_code}: {r.text[:300]}"
    user = r.json().get("user") or {}
    assert user.get("role") == expected_role, \
        f"{email} role={user.get('role')} (expected {expected_role})"


# =========================================================================
# (5) Regression — duplicate-email guard on /public/register/init 409
# =========================================================================
def test_duplicate_email_returns_409():
    body = {
        "email": "admin@projexino.com",
        "phone": "+91-9999999999",
        "company_name": "Iter38 Dup Co",
        "contact_name": "Iter38 Dup",
        "portal": "VENDOR",
        "plan_code": "TRIAL_VENDOR",
        "billing_cycle": "TRIAL",
    }
    r = _session().post(f"{API}/public/register/init", json=body, timeout=15)
    assert r.status_code == 409, f"expected 409 got {r.status_code}: {r.text[:300]}"


# =========================================================================
# (6) Regression — /procurement/grn (singular) still 200 for Org Admin
# =========================================================================
def test_procurement_grn_singular_ok():
    tok = _token(*DEMO_ORG_ADMIN)
    hdr = {"Authorization": f"Bearer {tok}"}
    r = _session().get(f"{API}/procurement/grn", headers=hdr, timeout=15)
    assert r.status_code == 200, f"grn {r.status_code}: {r.text[:200]}"


# =========================================================================
# (7) Regression — tenant-status gate: TRIAL_ORG tenant (haarsh) is ACTIVE
#     and does NOT get 403 on any core ERP endpoint
# =========================================================================
@pytest.mark.parametrize("ep", [
    "/procurement/grn",
    "/procurement/purchase-orders",
    "/procurement/requisitions",
    "/org/dashboard-kpis",
    "/org/effective-plan",
])
def test_trial_org_admin_no_403_on_core_endpoints(ep):
    tok = _token(*TRIAL_ORG_ADMIN)
    hdr = {"Authorization": f"Bearer {tok}"}
    r = _session().get(f"{API}{ep}", headers=hdr, timeout=15)
    assert r.status_code != 403, \
        f"{ep} returned 403 — tenant-status gate regression"
    assert r.status_code == 200, f"{ep} → {r.status_code}: {r.text[:200]}"
