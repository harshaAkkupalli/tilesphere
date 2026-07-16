"""
Iter-16: Org Admin Portal Overhaul — backend regression tests.

Covers:
- GET /api/org/dashboard-kpis
- /api/org/vendors CRUD
- GET /PATCH /api/org/profile
- GET /api/org/customers/search
- /api/org/dispatches GET/POST/PATCH
- PATCH /api/org/users/{id}/price-access
- PATCH /api/manufacturing/sales-orders/{id} (+ auto-create production order)
- POST /api/manufacturing/production-orders/{id}/stage-update
- GET /api/org/audit-detail/{kind}
- Regression: /api/org/effective-plan ENTERPRISE/23, /api/roles filter
- Multi-role login regression
"""
import os
import uuid
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")
WAREHOUSE = ("warehouse@stonewave.example", "Demo@123")
SALES_MGR = ("sales-manager@stonewave.example", "Demo@123")
DISTRIBUTOR = ("distributor@stonewave.example", "Demo@123")
VENDOR = ("demo-vendor@ceranexus.com", "Demo@123")
SUPER_ADMIN = ("admin@projexino.com", "Admin@123")


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def org_admin_headers():
    tok = _login(*ORG_ADMIN)
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(scope="module")
def super_admin_headers():
    tok = _login(*SUPER_ADMIN)
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(scope="module")
def created_ids():
    """Track ids to delete in module-scope teardown."""
    holder = {"vendors": [], "dispatches": [], "users": [], "production_orders": []}
    yield holder
    # Teardown — clean up
    try:
        tok = _login(*ORG_ADMIN)
        h = {"Authorization": f"Bearer {tok}"}
        for vid in holder["vendors"]:
            requests.delete(f"{API}/org/vendors/{vid}", headers=h, timeout=10)
        for did in holder["dispatches"]:
            # No delete endpoint for org_dispatches; patch to a tombstone status (best-effort)
            requests.patch(f"{API}/org/dispatches/{did}", headers=h, json={"status": "DELETED"}, timeout=10)
    except Exception:
        pass


# ---------- Auth / login regression ----------
@pytest.mark.parametrize("email,password", [ORG_ADMIN, WAREHOUSE, SALES_MGR, DISTRIBUTOR, VENDOR, SUPER_ADMIN])
def test_login_roles(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
    assert r.status_code == 200, f"{email} login: {r.status_code} {r.text[:200]}"
    j = r.json()
    assert "token" in j and isinstance(j["token"], str) and len(j["token"]) > 10
    assert "user" in j and j["user"]["email"] == email


# ---------- Dashboard KPIs ----------
def test_dashboard_kpis_shape(org_admin_headers):
    r = requests.get(f"{API}/org/dashboard-kpis", headers=org_admin_headers, timeout=20)
    assert r.status_code == 200, r.text
    j = r.json()
    for k in ("dispatch_month", "payments_month", "ar_outstanding", "ap_outstanding", "month_start"):
        assert k in j, f"missing key {k}"
    for sub in ("sqm", "value", "count"):
        assert sub in j["dispatch_month"]
    for sub in ("total", "count"):
        assert sub in j["payments_month"]
    assert isinstance(j["ar_outstanding"], (int, float))
    assert isinstance(j["ap_outstanding"], (int, float))


# ---------- Effective plan & roles regressions ----------
def test_effective_plan_enterprise_23(org_admin_headers):
    r = requests.get(f"{API}/org/effective-plan", headers=org_admin_headers, timeout=15)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j.get("plan_code") == "ENTERPRISE"
    assert len(j.get("enabled_roles") or []) == 23


def test_roles_filter_no_platform_for_org_admin(org_admin_headers):
    r = requests.get(f"{API}/roles", headers=org_admin_headers, timeout=15)
    assert r.status_code == 200
    roles = r.json()
    names = {x["name"] for x in roles if x.get("is_system")}
    forbidden = {"SUPER_ADMIN", "BUYER", "VENDOR_ADMIN", "VENDOR_STAFF", "DEALER", "DISTRIBUTOR",
                 "PROCUREMENT_MANAGER", "INVENTORY_MANAGER", "SALES_MANAGER", "CRM_EXECUTIVE", "SALES_COORDINATOR"}
    leaked = forbidden & names
    # SUPER_ADMIN must never leak; others may exist if in plan
    assert "SUPER_ADMIN" not in names
    assert "BUYER" not in names
    assert "VENDOR_ADMIN" not in names
    assert "DEALER" not in names


def test_org_users_quota_402_or_400_on_super_admin_role(org_admin_headers):
    r = requests.post(f"{API}/org/users", headers=org_admin_headers,
                      json={"email": f"TEST_{uuid.uuid4().hex[:6]}@stonewave.example", "full_name": "X", "role": "SUPER_ADMIN", "password": "Demo@123"}, timeout=15)
    assert r.status_code in (400, 402, 403)


# ---------- Org vendors CRUD ----------
def test_org_vendors_crud(org_admin_headers, created_ids):
    # Create
    payload = {"name": "TEST_Acme Clay Co", "contact_email": "vendor@test.example", "contact_phone": "9999911111", "gstin": "27ABCDE1234F1Z5", "category": "Raw"}
    r = requests.post(f"{API}/org/vendors", headers=org_admin_headers, json=payload, timeout=15)
    assert r.status_code == 200, r.text
    v = r.json()
    assert v["name"] == payload["name"]
    assert "id" in v
    created_ids["vendors"].append(v["id"])
    # List
    r2 = requests.get(f"{API}/org/vendors", headers=org_admin_headers, timeout=15)
    assert r2.status_code == 200
    assert any(x["id"] == v["id"] for x in r2.json())
    # Patch
    r3 = requests.patch(f"{API}/org/vendors/{v['id']}", headers=org_admin_headers,
                        json={"name": "TEST_Acme Clay Co", "contact_phone": "8888822222"}, timeout=15)
    assert r3.status_code == 200, r3.text
    assert r3.json()["contact_phone"] == "8888822222"
    # Delete
    r4 = requests.delete(f"{API}/org/vendors/{v['id']}", headers=org_admin_headers, timeout=15)
    assert r4.status_code == 200
    created_ids["vendors"].remove(v["id"])
    # Verify gone
    r5 = requests.get(f"{API}/org/vendors", headers=org_admin_headers, timeout=15)
    assert not any(x["id"] == v["id"] for x in r5.json())


# ---------- Org profile ----------
def test_org_profile_get_and_patch(org_admin_headers):
    r = requests.get(f"{API}/org/profile", headers=org_admin_headers, timeout=15)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "tenant_id" in j
    orig_address = j.get("address")
    new_addr = f"TEST Plot 9 - {uuid.uuid4().hex[:4]}"
    r2 = requests.patch(f"{API}/org/profile", headers=org_admin_headers, json={"address": new_addr}, timeout=15)
    assert r2.status_code == 200, r2.text
    assert r2.json()["address"] == new_addr
    # Restore
    requests.patch(f"{API}/org/profile", headers=org_admin_headers, json={"address": orig_address or ""}, timeout=15)


# ---------- Customer search ----------
def test_customers_search(org_admin_headers):
    r = requests.get(f"{API}/org/customers/search?q=", headers=org_admin_headers, timeout=15)
    assert r.status_code == 200
    assert isinstance(r.json(), list)
    r2 = requests.get(f"{API}/org/customers/search?q=zzznoexistxxx", headers=org_admin_headers, timeout=15)
    assert r2.status_code == 200
    assert isinstance(r2.json(), list)


# ---------- Org dispatches ----------
def test_org_dispatches_lifecycle(org_admin_headers, created_ids):
    payload = {"customer_name": "TEST Buyer Co", "vehicle_no": "MH12-TEST", "total_sqm": 120, "total_value": 240000}
    r = requests.post(f"{API}/org/dispatches", headers=org_admin_headers, json=payload, timeout=15)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["customer_name"] == payload["customer_name"]
    assert d.get("number", "").startswith("DSP-")
    created_ids["dispatches"].append(d["id"])

    r2 = requests.get(f"{API}/org/dispatches", headers=org_admin_headers, timeout=15)
    assert r2.status_code == 200
    assert any(x["id"] == d["id"] for x in r2.json())

    r3 = requests.patch(f"{API}/org/dispatches/{d['id']}", headers=org_admin_headers, json={"status": "DELIVERED"}, timeout=15)
    assert r3.status_code == 200
    assert r3.json()["status"] == "DELIVERED"


# ---------- Price-access toggle ----------
def test_price_access_toggle(org_admin_headers):
    # Find a tenant user (sales-exec1)
    r = requests.get(f"{API}/org/users", headers=org_admin_headers, timeout=15)
    assert r.status_code == 200
    users = r.json()
    target = next((u for u in users if u["email"] == "sales-exec1@stonewave.example"), None)
    if not target:
        pytest.skip("No sales-exec1 user found in tenant")
    uid = target["id"]
    r1 = requests.patch(f"{API}/org/users/{uid}/price-access", headers=org_admin_headers, json={"price_access": True}, timeout=15)
    assert r1.status_code == 200, r1.text
    assert r1.json() == {"id": uid, "price_access": True}
    r2 = requests.patch(f"{API}/org/users/{uid}/price-access", headers=org_admin_headers, json={"price_access": False}, timeout=15)
    assert r2.status_code == 200
    assert r2.json()["price_access"] is False


# ---------- Sales-order PATCH (best-effort: may not find order) ----------
def test_sales_order_patch_ok(org_admin_headers):
    fake_id = "non-existent-id-" + uuid.uuid4().hex[:6]
    r = requests.patch(f"{API}/manufacturing/sales-orders/{fake_id}", headers=org_admin_headers,
                       json={"status": "ACCEPTED", "production_status": "QUEUED"}, timeout=15)
    # Endpoint should accept and return ok:true even when no row matches (idempotent / no-op)
    assert r.status_code == 200, r.text
    assert r.json().get("ok") is True


# ---------- Production stage-update ----------
def test_production_stage_update(org_admin_headers, super_admin_headers):
    # Try to find an existing production order
    r = requests.get(f"{API}/manufacturing/production-orders", headers=org_admin_headers, timeout=15)
    assert r.status_code == 200, r.text
    orders = r.json() if isinstance(r.json(), list) else r.json().get("items") or []
    if not orders:
        # Seed via POST
        r2 = requests.post(f"{API}/manufacturing/production-orders", headers=org_admin_headers,
                           json={"product_name": "TEST tile", "quantity": 10}, timeout=15)
        if r2.status_code != 200:
            pytest.skip(f"Cannot create production order: {r2.status_code} {r2.text[:120]}")
        po = r2.json()
        pid = po.get("id")
    else:
        pid = orders[0]["id"]
    r3 = requests.post(f"{API}/manufacturing/production-orders/{pid}/stage-update", headers=org_admin_headers,
                       json={"stage": "KILN", "status": "IN_PROGRESS", "note": "firing started TEST"}, timeout=15)
    assert r3.status_code == 200, r3.text
    j = r3.json()
    assert j["stage"] == "KILN"
    assert j["status"] == "IN_PROGRESS"
    assert j["actor_role"] == "ORG_ADMIN"


# ---------- Audit detail ----------
@pytest.mark.parametrize("kind", ["users", "items", "vendors", "dispatches", "vendor_invoices"])
def test_audit_detail_known(org_admin_headers, kind):
    r = requests.get(f"{API}/org/audit-detail/{kind}", headers=org_admin_headers, timeout=15)
    assert r.status_code == 200, r.text
    assert isinstance(r.json(), list)


def test_audit_detail_unknown(org_admin_headers):
    r = requests.get(f"{API}/org/audit-detail/foobar", headers=org_admin_headers, timeout=15)
    assert r.status_code == 404


# ---------- 403 enforcement ----------
def test_org_profile_patch_requires_org_admin():
    tok = _login(*WAREHOUSE)
    h = {"Authorization": f"Bearer {tok}"}
    r = requests.patch(f"{API}/org/profile", headers=h, json={"address": "x"}, timeout=15)
    assert r.status_code == 403


def test_price_access_requires_org_admin():
    tok = _login(*WAREHOUSE)
    h = {"Authorization": f"Bearer {tok}"}
    r = requests.patch(f"{API}/org/users/fake-id/price-access", headers=h, json={"price_access": True}, timeout=15)
    assert r.status_code == 403
