"""iter-41 backend tests:
  - Cascade delete of a registration (hard-delete tenant + users + welcome_messages + login_attempts)
  - Deleted-registrations snapshot list endpoint
  - Tenant users drilldown (grouped by role, recent_logins)
  - Regression: duplicate email guard on public/register/init
  - Regression: 9 demo accounts still log in
"""

import os
import time
import uuid
import pytest
import requests

def _load_backend_url():
    if os.environ.get("REACT_APP_BACKEND_URL"):
        return os.environ["REACT_APP_BACKEND_URL"].rstrip("/")
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.strip().startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip().rstrip("/")
    raise RuntimeError("REACT_APP_BACKEND_URL not found")

BASE = _load_backend_url()
API = f"{BASE}/api"

SA_EMAIL = "admin@projexino.com"
SA_PASSWORD = "Admin@123"


# ────────────────────── fixtures ──────────────────────
@pytest.fixture(scope="module")
def sa_token():
    r = requests.post(f"{API}/auth/login", json={"email": SA_EMAIL, "password": SA_PASSWORD}, timeout=30)
    assert r.status_code == 200, f"SA login failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("token") or r.json().get("access_token")
    assert tok
    return tok


@pytest.fixture(scope="module")
def sa_headers(sa_token):
    return {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}


def _make_registration(tag=None):
    """Create a fresh throwaway pending registration; return the dict."""
    t = tag or uuid.uuid4().hex[:8]
    email = f"test_iter41_{t}@bugtestco.com"
    payload = {
        "company_name": f"TEST iter41 Co {t}",
        "contact_name": f"Iter41 Contact {t}",
        "email": email,
        "phone": f"+91{9000000000 + int(t[:6], 16) % 100000000}",
        "portal": "ORGANIZATION",
        "plan_code": "TRIAL_ORG",
        "billing_cycle": "TRIAL",
        "gstin": "",
        "address": "Test Address",
        "message": "iter-41 automated test registration",
    }
    r = requests.post(f"{API}/public/register/init", json=payload, timeout=30)
    assert r.status_code == 200, f"register/init failed: {r.status_code} {r.text[:200]}"
    data = r.json()
    return data, email


# ────────────────────── STAGE 2: cascade delete ──────────────────────

class TestCascadeDelete:
    def test_hard_delete_pending_registration_cascades(self, sa_headers):
        reg, email = _make_registration()
        reg_id = reg.get("registration_id") or reg.get("id")
        assert reg_id, f"register/init returned no id: {reg}"

        # Delete while still PENDING_APPROVAL — cascade_counts should include the row itself
        r = requests.delete(f"{API}/admin/pending-registrations/{reg_id}", headers=sa_headers, timeout=30)
        assert r.status_code == 200, f"delete failed: {r.status_code} {r.text[:200]}"
        body = r.json()
        assert body.get("ok") is True
        assert body.get("deleted_registration_id") == reg_id
        assert "cascade_counts" in body
        # snapshot present in deleted-registrations list
        r2 = requests.get(f"{API}/admin/deleted-registrations", headers=sa_headers, timeout=30)
        assert r2.status_code == 200
        snap = next((x for x in r2.json() if x.get("registration_id") == reg_id), None)
        assert snap is not None, "deleted snapshot not stored"
        assert snap.get("email") == email
        assert snap.get("deleted_by") == SA_EMAIL

    def test_approved_registration_cascade_deletes_tenant_users(self, sa_headers):
        # 1. create + approve to provision a real tenant with user
        reg, email = _make_registration()
        reg_id = reg.get("registration_id") or reg.get("id")

        r_ap = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                             headers=sa_headers, timeout=45)
        assert r_ap.status_code == 200, f"approve failed: {r_ap.status_code} {r_ap.text[:200]}"
        approved = r_ap.json()
        tenant_id = approved.get("tenant_id") or approved.get("provisioned_tenant_id")
        assert tenant_id, f"no tenant_id in approve response: {approved}"

        # 2. verify tenant users drilldown returns >= 1 user (admin)
        r_dd = requests.get(f"{API}/admin/tenants/{tenant_id}/users", headers=sa_headers, timeout=30)
        assert r_dd.status_code == 200
        dd = r_dd.json()
        assert dd.get("total_users") >= 1
        assert "grouped_by_role" in dd and isinstance(dd["grouped_by_role"], dict)
        assert any(u.get("email") == email for u in dd.get("users", []))

        # 3. delete now → cascade should remove >=1 user and 1 tenant
        r_del = requests.delete(f"{API}/admin/pending-registrations/{reg_id}",
                                headers=sa_headers, timeout=45)
        assert r_del.status_code == 200
        cc = r_del.json().get("cascade_counts", {})
        assert cc.get("users", 0) >= 1, f"expected >=1 user cascade, got {cc}"
        assert cc.get("tenants", 0) == 1, f"expected 1 tenant cascade, got {cc}"

        # 4. tenant drilldown now 404
        r_dd2 = requests.get(f"{API}/admin/tenants/{tenant_id}/users", headers=sa_headers, timeout=30)
        assert r_dd2.status_code == 404

        # 5. login of deleted admin fails
        r_login = requests.post(f"{API}/auth/login",
                                json={"email": email, "password": "timesphere@2026"},
                                timeout=30)
        assert r_login.status_code in (401, 403), \
            f"deleted admin should not be able to log in, got {r_login.status_code}"

        # 6. snapshot has user_count >= 1 & cascade_counts breakdown
        r_list = requests.get(f"{API}/admin/deleted-registrations", headers=sa_headers, timeout=30)
        assert r_list.status_code == 200
        snap = next((x for x in r_list.json() if x.get("registration_id") == reg_id), None)
        assert snap is not None
        assert snap.get("user_count", 0) >= 1
        assert snap.get("cascade_counts", {}).get("users", 0) >= 1

    def test_delete_nonexistent_returns_404(self, sa_headers):
        r = requests.delete(f"{API}/admin/pending-registrations/does-not-exist-xyz",
                            headers=sa_headers, timeout=15)
        assert r.status_code == 404


# ────────────────────── STAGE 3: deleted-registrations list ──────────────────────

class TestDeletedRegistrationsListing:
    def test_list_endpoint_returns_array(self, sa_headers):
        r = requests.get(f"{API}/admin/deleted-registrations", headers=sa_headers, timeout=30)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_list_endpoint_requires_super_admin(self):
        r = requests.get(f"{API}/admin/deleted-registrations", timeout=15)
        assert r.status_code in (401, 403)


# ────────────────────── STAGE 4: tenant drilldown ──────────────────────

class TestTenantDrilldown:
    def test_drilldown_returns_shape(self, sa_headers):
        # find any APPROVED registration with tenant
        r = requests.get(f"{API}/admin/pending-registrations?status=APPROVED",
                         headers=sa_headers, timeout=30)
        assert r.status_code == 200
        rows = r.json()
        target = next((x for x in rows if x.get("provisioned_tenant_id")), None)
        if not target:
            pytest.skip("no APPROVED registration with tenant available")
        tid = target["provisioned_tenant_id"]
        r2 = requests.get(f"{API}/admin/tenants/{tid}/users", headers=sa_headers, timeout=30)
        assert r2.status_code == 200
        body = r2.json()
        assert "tenant" in body
        assert "total_users" in body
        assert "grouped_by_role" in body
        assert "users" in body
        assert isinstance(body["grouped_by_role"], dict)
        # each user has recent_logins key
        for u in body["users"]:
            assert "recent_logins" in u
            assert isinstance(u["recent_logins"], list)

    def test_drilldown_requires_super_admin(self):
        r = requests.get(f"{API}/admin/tenants/anything/users", timeout=15)
        assert r.status_code in (401, 403)

    def test_drilldown_404_for_bogus_tenant(self, sa_headers):
        r = requests.get(f"{API}/admin/tenants/no-such-tenant-uuid/users",
                         headers=sa_headers, timeout=15)
        assert r.status_code == 404


# ────────────────────── STAGE 6: regression ──────────────────────

class TestRegression:
    def test_duplicate_email_guard(self, sa_headers):
        reg, email = _make_registration()
        # 2nd submit with same email → 409
        payload = {
            "company_name": "Duplicate Test",
            "contact_name": "Dup",
            "email": email,
            "phone": "+919999999999",
            "portal": "ORGANIZATION",
            "plan_code": "TRIAL_ORG",
            "billing_cycle": "TRIAL",
        }
        r = requests.post(f"{API}/public/register/init", json=payload, timeout=30)
        assert r.status_code == 409, f"expected 409 for duplicate email, got {r.status_code} {r.text[:200]}"

        # cleanup
        reg_id = reg.get("registration_id") or reg.get("id")
        requests.delete(f"{API}/admin/pending-registrations/{reg_id}", headers=sa_headers, timeout=15)

    @pytest.mark.parametrize("email,password", [
        ("admin@projexino.com", "Admin@123"),
        ("org-admin@stonewave.example", "Demo@123"),
        ("procurement@stonewave.example", "Demo@123"),
        ("sales-manager@stonewave.example", "Demo@123"),
        ("distributor@stonewave.example", "Demo@123"),
        ("warehouse@stonewave.example", "Demo@123"),
        ("demo-vendor@ceranexus.com", "Demo@123"),
        ("dealer@morbihub.example", "Demo@123"),
        ("demo-buyer@ceranexus.com", "Demo@123"),
    ])
    def test_demo_accounts_login(self, email, password):
        r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=30)
        assert r.status_code == 200, f"{email} login failed: {r.status_code} {r.text[:120]}"
        assert r.json().get("token") or r.json().get("access_token")

    def test_trial_org_and_test_accounts(self):
        for em in ("haaharshavardhan85@gmail.com", "vendortest@projexino.com", "distributortest@projexino.com"):
            r = requests.post(f"{API}/auth/login", json={"email": em, "password": "Demo@123"}, timeout=30)
            assert r.status_code == 200, f"{em} login failed: {r.status_code} {r.text[:120]}"
