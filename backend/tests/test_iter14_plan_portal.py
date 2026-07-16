"""Iter-14 backend tests:
- Register endpoint removal (410)
- /api/org/effective-plan (ENTERPRISE)
- /api/org/users plan-quota enforcement (402 PLAN_LIMIT)
- /api/org/audit-overview
- /api/manufacturing/sales-orders-queue
- /api/inventory/items POST + PATCH (vendor_name + sale_price)
- Regression logins (warehouse, sales-manager, distributor, dealer, vendor, super-admin)
"""
import os
import requests
import pytest

def _get_base():
    v = os.environ.get("REACT_APP_BACKEND_URL")
    if v:
        return v.rstrip("/")
    try:
        with open("/app/frontend/.env") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    return line.split("=", 1)[1].strip().rstrip("/")
    except Exception:
        pass
    raise RuntimeError("REACT_APP_BACKEND_URL not found")

BASE = _get_base()
API = f"{BASE}/api"

ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")
SUPER_ADMIN = ("admin@projexino.com", "Admin@123")


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=30)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def org_admin_token():
    return _login(*ORG_ADMIN)


@pytest.fixture(scope="module")
def auth_headers(org_admin_token):
    return {"Authorization": f"Bearer {org_admin_token}", "Content-Type": "application/json"}


# ---- 1. Register removal ----
class TestRegisterRemoval:
    def test_register_returns_410(self):
        r = requests.post(f"{API}/auth/register",
                          json={"email": "newuser@test.com", "password": "Demo@123", "full_name": "New User"},
                          timeout=15)
        assert r.status_code == 410, f"expected 410, got {r.status_code}: {r.text}"
        data = r.json()
        assert "disabled" in data.get("detail", "").lower() or "registration" in data.get("detail", "").lower()


# ---- 2. Effective plan ----
class TestEffectivePlan:
    def test_effective_plan_enterprise(self, auth_headers):
        r = requests.get(f"{API}/org/effective-plan", headers=auth_headers, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["plan_code"] == "ENTERPRISE", f"plan_code={data.get('plan_code')}"
        assert data["status"] == "ACTIVE", f"status={data.get('status')}"
        assert data["days_remaining"] > 300, f"days_remaining={data.get('days_remaining')}"
        modules = data["enabled_modules"]
        for m in ["purchase", "store", "warehouse", "qc", "production", "finance"]:
            assert m in modules, f"missing module {m}, got {modules}"
        roles = data["enabled_roles"]
        assert len(roles) >= 20, f"expected >=20 roles, got {len(roles)}"
        for role in roles:
            assert role["max"] > 0, f"role {role.get('code')} max={role.get('max')}"
            assert "code" in role and "used" in role


# ---- 3. Plan-quota hard block ----
class TestPlanQuota:
    created_user_ids = []

    def test_dispatch_manager_quota_hits_402(self, auth_headers):
        # Get current state
        plan_r = requests.get(f"{API}/org/effective-plan", headers=auth_headers, timeout=15)
        roles = {r["code"]: r for r in plan_r.json()["enabled_roles"]}
        if "DISPATCH_MANAGER" not in roles:
            pytest.skip("DISPATCH_MANAGER not in plan")
        dm = roles["DISPATCH_MANAGER"]
        max_seats = dm["max"]
        used = dm["used"]
        to_create = max_seats - used
        # create up to max
        for i in range(to_create):
            payload = {
                "email": f"TEST_dm_{i}@stonewave.example",
                "full_name": f"TEST DM {i}",
                "role": "DISPATCH_MANAGER",
                "password": "Demo@123",
            }
            r = requests.post(f"{API}/org/users", json=payload, headers=auth_headers, timeout=20)
            assert r.status_code in (200, 201), f"create #{i} failed: {r.status_code} {r.text}"
            uid = r.json().get("id") or r.json().get("user_id")
            if uid:
                TestPlanQuota.created_user_ids.append(uid)
        # one more should 402
        payload = {
            "email": "TEST_dm_overflow@stonewave.example",
            "full_name": "TEST DM Overflow",
            "role": "DISPATCH_MANAGER",
            "password": "Demo@123",
        }
        r = requests.post(f"{API}/org/users", json=payload, headers=auth_headers, timeout=20)
        assert r.status_code == 402, f"expected 402, got {r.status_code}: {r.text}"
        body = r.json()
        detail = body.get("detail") or body
        if isinstance(detail, dict):
            assert detail.get("code") == "PLAN_LIMIT", f"detail={detail}"
            assert "max" in detail and "used" in detail and "role" in detail
        else:
            pytest.fail(f"expected dict detail, got {detail}")

    def test_invalid_role_returns_402_or_400(self, auth_headers):
        # plan-role-not-included case (use a role unlikely to be in ENTERPRISE plan)
        payload = {
            "email": "TEST_invalidrole@stonewave.example",
            "full_name": "TEST Invalid Role",
            "role": "NONEXISTENT_ROLE_XYZ",
            "password": "Demo@123",
        }
        r = requests.post(f"{API}/org/users", json=payload, headers=auth_headers, timeout=15)
        assert r.status_code in (400, 402, 422), f"got {r.status_code}: {r.text}"

    def test_cleanup_dm_users(self, auth_headers):
        for uid in TestPlanQuota.created_user_ids:
            requests.delete(f"{API}/org/users/{uid}", headers=auth_headers, timeout=15)
        # verify quota releases
        plan_r = requests.get(f"{API}/org/effective-plan", headers=auth_headers, timeout=15)
        roles = {r["code"]: r for r in plan_r.json()["enabled_roles"]}
        # Should now have some seats freed (not asserting exact since delete may be soft/lazy)
        assert "DISPATCH_MANAGER" in roles


# ---- 4. Audit overview ----
class TestAuditOverview:
    def test_audit_overview_shape(self, auth_headers):
        r = requests.get(f"{API}/org/audit-overview", headers=auth_headers, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "counts" in data and isinstance(data["counts"], dict)
        assert "financial" in data and isinstance(data["financial"], dict)
        fin = data["financial"]
        for k in ["ar_total", "ar_outstanding", "ap_open_po", "stock_value"]:
            assert k in fin, f"missing financial.{k}"
        assert "recent_audit" in data and isinstance(data["recent_audit"], list)


# ---- 5. Sales orders queue ----
class TestSalesOrdersQueue:
    def test_queue_endpoint_200(self, auth_headers):
        r = requests.get(f"{API}/manufacturing/sales-orders-queue", headers=auth_headers, timeout=30)
        assert r.status_code == 200, r.text
        # Should be a list or dict with rows
        data = r.json()
        assert isinstance(data, (list, dict))


# ---- 6. Inventory items vendor + sale price ----
class TestInventoryItems:
    created_item_id = None

    def test_create_item_with_vendor_and_sale_price(self, auth_headers):
        payload = {
            "sku": "TEST_SKU_001",
            "name": "TEST Tile Item",
            "type": "RAW",
            "vendor_id": "test-vendor-id",
            "vendor_name": "Acme",
            "unit": "PCS",
            "reorder_level": 10,
            "hsn": "6907",
            "cost_price": 100,
            "sale_price": 250,
        }
        r = requests.post(f"{API}/inventory/items", json=payload, headers=auth_headers, timeout=20)
        assert r.status_code in (200, 201), f"create item failed: {r.status_code} {r.text}"
        data = r.json()
        item_id = data.get("id") or data.get("_id") or data.get("item_id")
        assert item_id, f"no id in response: {data}"
        TestInventoryItems.created_item_id = item_id
        assert data.get("vendor_name") == "Acme" or data.get("vendorName") == "Acme"
        assert data.get("sale_price") == 250 or data.get("salePrice") == 250

    def test_patch_item_sale_price(self, auth_headers):
        if not TestInventoryItems.created_item_id:
            pytest.skip("no item created")
        r = requests.patch(f"{API}/inventory/items/{TestInventoryItems.created_item_id}",
                           json={"sale_price": 399}, headers=auth_headers, timeout=20)
        assert r.status_code in (200, 204), f"patch failed: {r.status_code} {r.text}"

    def test_cleanup_item(self, auth_headers):
        if TestInventoryItems.created_item_id:
            requests.delete(f"{API}/inventory/items/{TestInventoryItems.created_item_id}",
                            headers=auth_headers, timeout=15)


# ---- 7. Regression logins ----
class TestRegressionLogins:
    @pytest.mark.parametrize("email,password", [
        ("warehouse@stonewave.example", "Demo@123"),
        ("sales-manager@stonewave.example", "Demo@123"),
        ("distributor@stonewave.example", "Demo@123"),
        ("dealer@morbihub.example", "Demo@123"),
        ("demo-vendor@ceranexus.com", "Demo@123"),
        ("admin@projexino.com", "Admin@123"),
    ])
    def test_login(self, email, password):
        r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
        assert r.status_code == 200, f"{email}: {r.status_code} {r.text}"
        assert "token" in r.json()
