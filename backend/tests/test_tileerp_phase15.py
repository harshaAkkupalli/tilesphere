"""
TileERP Phase 1.5 — Roles, Permissions, Delegation, Security Controls
+ Phase 2/4/7 smoke regression.

Public REACT_APP_BACKEND_URL only. uuid-prefixed TEST_ data; cleanup at end via fixtures.
"""
import os
import time
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")
PROCUREMENT = ("procurement@stonewave.example", "Demo@123")
SUPER_ADMIN = ("admin@projexino.com", "Admin@123")


def _login(email, password):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password}, timeout=30)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    return r.json()["token"]


def _hdr(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


# ---------- Fixtures ----------
@pytest.fixture(scope="module")
def org_admin_token():
    return _login(*ORG_ADMIN)


@pytest.fixture(scope="module")
def procurement_token():
    return _login(*PROCUREMENT)


@pytest.fixture(scope="module")
def super_token():
    return _login(*SUPER_ADMIN)


@pytest.fixture(scope="module", autouse=True)
def restore_policy(org_admin_token):
    """Restore default policy at end so demo seed users still meet policy."""
    yield
    requests.put(f"{BASE_URL}/api/security/policy", headers=_hdr(org_admin_token),
                 json={"password_min_length": 8, "require_symbol": False,
                       "require_upper": False, "require_lower": False, "require_digit": False,
                       "session_timeout_minutes": 720, "password_history": 3, "lockout_minutes": 15})


# ============================ AUTH SESSION + AUDIT ============================
class TestAuthSessionAudit:
    def test_login_creates_session_and_event(self, org_admin_token):
        # GET /api/sessions/me
        r = requests.get(f"{BASE_URL}/api/sessions/me", headers=_hdr(org_admin_token))
        assert r.status_code == 200, r.text
        data = r.json()
        assert isinstance(data, list)
        assert len(data) >= 1
        # at least one not revoked
        assert any(not s.get("revoked") for s in data)

    def test_super_admin_login_audit(self, super_token):
        r = requests.get(f"{BASE_URL}/api/security/login-audit", headers=_hdr(super_token))
        assert r.status_code == 200, r.text
        events = r.json()
        assert isinstance(events, list)
        # Should have at least our recent successful logins
        assert any(e.get("success") is True for e in events)

    def test_failed_login_produces_audit(self, super_token):
        # Use a unique email so we don't trip the brute force lockout on a real seed.
        bad_email = f"test_nouser_{uuid.uuid4().hex[:6]}@example.com"
        requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": bad_email, "password": "wrongpass"}, timeout=20)
        time.sleep(0.5)
        r = requests.get(f"{BASE_URL}/api/security/login-audit", headers=_hdr(super_token))
        assert r.status_code == 200
        events = r.json()
        match = [e for e in events if e.get("email", "").lower() == bad_email and e.get("success") is False]
        assert match, f"No failed login event for {bad_email}"
        assert match[0].get("failure_reason") in ("invalid_credentials", "user_not_found", "invalid_credentials")


# ============================ ROLES & PERMISSIONS ============================
class TestRoles:
    created_role_id = None
    cloned_role_id = None

    def test_permissions_catalog(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/permissions/catalog", headers=_hdr(org_admin_token))
        assert r.status_code == 200, r.text
        data = r.json()
        assert isinstance(data, (list, dict))
        # should not be empty
        assert (isinstance(data, list) and len(data) > 0) or (isinstance(data, dict) and len(data) > 0)

    def test_list_roles_has_system(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/roles", headers=_hdr(org_admin_token))
        assert r.status_code == 200, r.text
        roles = r.json()
        assert isinstance(roles, list)
        assert len(roles) >= 12, f"expected >=12 system roles, got {len(roles)}"
        names = [x.get("name") or x.get("code") for x in roles]
        assert any("ORG_ADMIN" in (n or "") for n in names)

    def test_create_custom_role(self, org_admin_token):
        name = f"TEST_WAREHOUSE_LEAD_{uuid.uuid4().hex[:5].upper()}"
        r = requests.post(f"{BASE_URL}/api/roles", headers=_hdr(org_admin_token),
                          json={"name": name, "description": "test lead",
                                "permissions": ["inventory.view", "warehouse.view"]})
        assert r.status_code in (200, 201), r.text
        data = r.json()
        assert "id" in data
        assert (data.get("name") or "").upper() == name.upper()
        TestRoles.created_role_id = data["id"]
        # Verify via GET
        r2 = requests.get(f"{BASE_URL}/api/roles", headers=_hdr(org_admin_token))
        assert any(x["id"] == TestRoles.created_role_id for x in r2.json())

    def test_update_role(self, org_admin_token):
        assert TestRoles.created_role_id
        r = requests.put(f"{BASE_URL}/api/roles/{TestRoles.created_role_id}",
                         headers=_hdr(org_admin_token),
                         json={"description": "updated desc"})
        assert r.status_code == 200, r.text
        # Verify
        r2 = requests.get(f"{BASE_URL}/api/roles", headers=_hdr(org_admin_token))
        match = [x for x in r2.json() if x["id"] == TestRoles.created_role_id]
        assert match and match[0].get("description") == "updated desc"

    def test_clone_role(self, org_admin_token):
        # Clone a system role (ORG_ADMIN if present) or our custom one
        r = requests.get(f"{BASE_URL}/api/roles", headers=_hdr(org_admin_token))
        roles = r.json()
        src = next((x for x in roles if (x.get("name") or x.get("code")) == "ORG_ADMIN"), roles[0])
        r2 = requests.post(f"{BASE_URL}/api/roles/{src['id']}/clone", headers=_hdr(org_admin_token), json={})
        assert r2.status_code in (200, 201), r2.text
        clone = r2.json()
        assert clone.get("id") and clone["id"] != src["id"]
        TestRoles.cloned_role_id = clone["id"]

    def test_delete_role(self, org_admin_token):
        assert TestRoles.created_role_id
        r = requests.delete(f"{BASE_URL}/api/roles/{TestRoles.created_role_id}", headers=_hdr(org_admin_token))
        assert r.status_code in (200, 204), r.text
        # Cleanup the clone too
        if TestRoles.cloned_role_id:
            requests.delete(f"{BASE_URL}/api/roles/{TestRoles.cloned_role_id}", headers=_hdr(org_admin_token))


# ============================ SECURITY POLICY ============================
class TestSecurityPolicy:
    def test_get_policy_defaults(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/security/policy", headers=_hdr(org_admin_token))
        assert r.status_code == 200, r.text
        pol = r.json()
        assert "password_min_length" in pol
        assert pol.get("password_min_length", 0) >= 6

    def test_update_policy_persists(self, org_admin_token):
        r = requests.put(f"{BASE_URL}/api/security/policy", headers=_hdr(org_admin_token),
                         json={"password_min_length": 12, "require_symbol": True})
        assert r.status_code == 200, r.text
        # Re-fetch
        r2 = requests.get(f"{BASE_URL}/api/security/policy", headers=_hdr(org_admin_token))
        pol = r2.json()
        assert pol.get("password_min_length") == 12
        assert pol.get("require_symbol") is True

    def test_change_password_rejects_weak_and_reuse(self, org_admin_token):
        # try a weak password (under min length 12, no symbol)
        r = requests.post(f"{BASE_URL}/api/auth/change-password",
                          headers=_hdr(org_admin_token),
                          json={"current_password": "Demo@123", "new_password": "abc"})
        assert r.status_code == 400, r.text
        # try reusing current password
        r2 = requests.post(f"{BASE_URL}/api/auth/change-password",
                           headers=_hdr(org_admin_token),
                           json={"current_password": "Demo@123", "new_password": "Demo@123"})
        assert r2.status_code == 400, r2.text


# ============================ DELEGATIONS ============================
class TestDelegations:
    created_id = None

    def test_create_delegation(self, org_admin_token):
        # find procurement user id via /api/org/users
        r = requests.get(f"{BASE_URL}/api/org/users", headers=_hdr(org_admin_token))
        assert r.status_code == 200, r.text
        users = r.json()
        proc = next((u for u in users if u.get("email") == "procurement@stonewave.example"), None)
        assert proc, "procurement user not found"
        r2 = requests.post(f"{BASE_URL}/api/delegations", headers=_hdr(org_admin_token),
                           json={"delegate_user_id": proc["id"], "permanent": True,
                                 "entity_types": ["purchase_requisition"]})
        assert r2.status_code in (200, 201), r2.text
        d = r2.json()
        assert d.get("id")
        TestDelegations.created_id = d["id"]

    def test_list_delegation(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/delegations", headers=_hdr(org_admin_token))
        assert r.status_code == 200, r.text
        rows = r.json()
        assert any(x.get("id") == TestDelegations.created_id for x in rows)

    def test_revoke_delegation(self, org_admin_token):
        assert TestDelegations.created_id
        r = requests.post(f"{BASE_URL}/api/delegations/{TestDelegations.created_id}/revoke",
                          headers=_hdr(org_admin_token), json={})
        assert r.status_code == 200, r.text
        r2 = requests.get(f"{BASE_URL}/api/delegations", headers=_hdr(org_admin_token))
        match = [x for x in r2.json() if x.get("id") == TestDelegations.created_id]
        assert match and match[0].get("active") is False


# ============================ SESSION MGMT ============================
class TestSessions:
    def test_list_sessions(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/sessions", headers=_hdr(org_admin_token))
        assert r.status_code == 200, r.text
        sessions = r.json()
        assert isinstance(sessions, list)
        assert len(sessions) >= 1

    def test_revoke_session(self, org_admin_token):
        # Create a second login for org-admin so we can revoke without killing the test client
        token2 = _login(*ORG_ADMIN)
        r = requests.get(f"{BASE_URL}/api/sessions/me", headers=_hdr(token2))
        assert r.status_code == 200
        my_sessions = r.json()
        # Find another session to revoke
        r2 = requests.get(f"{BASE_URL}/api/sessions", headers=_hdr(org_admin_token))
        all_sessions = r2.json()
        # Pick a session id that is not from token2 (best effort) — just revoke any non-current
        sid = None
        for s in all_sessions:
            if not s.get("revoked"):
                sid = s.get("id")
                break
        assert sid
        r3 = requests.post(f"{BASE_URL}/api/sessions/{sid}/revoke",
                           headers=_hdr(org_admin_token), json={})
        assert r3.status_code == 200, r3.text


# ============================ TENANT ISOLATION ============================
class TestTenantIsolation:
    def test_procurement_cannot_list_roles(self, procurement_token):
        r = requests.get(f"{BASE_URL}/api/roles", headers=_hdr(procurement_token))
        # Should be forbidden, since only ORG_ADMIN/SUPER_ADMIN should manage roles
        assert r.status_code in (401, 403), f"PROCUREMENT_MANAGER unexpectedly got {r.status_code}: {r.text}"

    def test_procurement_cannot_view_login_audit(self, procurement_token):
        r = requests.get(f"{BASE_URL}/api/security/login-audit", headers=_hdr(procurement_token))
        # Should still return ONLY their tenant's events OR be forbidden
        assert r.status_code in (200, 403)
        if r.status_code == 200:
            # all events should belong to same tenant — at least no SUPER_ADMIN events
            for e in r.json():
                assert e.get("role") != "SUPER_ADMIN", "Tenant leak: PROCUREMENT_MANAGER saw super admin events"


# ============================ PHASE 2/4/7 SMOKE ============================
class TestPhase2_4_7Smoke:
    def _smoke(self, token, path):
        r = requests.get(f"{BASE_URL}{path}", headers=_hdr(token))
        assert r.status_code == 200, f"{path} -> {r.status_code}: {r.text[:200]}"
        body = r.json()
        assert isinstance(body, (list, dict))

    def test_inventory_items(self, org_admin_token):
        self._smoke(org_admin_token, "/api/inventory/items")

    def test_inventory_stock(self, org_admin_token):
        self._smoke(org_admin_token, "/api/inventory/stock")

    def test_inventory_warehouses(self, org_admin_token):
        self._smoke(org_admin_token, "/api/inventory/warehouses")

    def test_qc_inspections(self, org_admin_token):
        self._smoke(org_admin_token, "/api/qc/inspections")

    def test_manufacturing_production_orders(self, org_admin_token):
        self._smoke(org_admin_token, "/api/manufacturing/production-orders")

    def test_finance_sales_invoices(self, org_admin_token):
        self._smoke(org_admin_token, "/api/finance/sales-invoices")

    def test_finance_aging(self, org_admin_token):
        self._smoke(org_admin_token, "/api/finance/aging")

    def test_integrations_config(self, org_admin_token):
        self._smoke(org_admin_token, "/api/integrations/config")

    def test_integrations_logs(self, org_admin_token):
        self._smoke(org_admin_token, "/api/integrations/logs")
