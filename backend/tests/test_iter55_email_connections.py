"""iter-55 backend tests — Tenant email connections + registration notification hooks."""
import os
import time
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
SA_EMAIL = "admin@projexino.com"
SA_PASS = "Admin@123"


# ─────────────── fixtures ───────────────
@pytest.fixture(scope="module")
def sa_token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": SA_EMAIL, "password": SA_PASS}, timeout=15)
    assert r.status_code == 200, f"SA login failed: {r.status_code} {r.text}"
    tok = r.json().get("token")
    assert tok, "No token in SA login response"
    return tok


@pytest.fixture(scope="module")
def sa_headers(sa_token):
    return {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def some_tenant_id(sa_headers):
    r = requests.get(f"{BASE_URL}/api/admin/email-connections", headers=sa_headers, timeout=15)
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list) and len(data) > 0
    # Pick a tenant that already has an admin user (to avoid noisy configs) — first with admin_email
    for row in data:
        if row.get("admin_email"):
            return row["tenant_id"]
    return data[0]["tenant_id"]


# ─────────────── list endpoint ───────────────
class TestEmailConnectionsList:
    def test_list_ok_super_admin(self, sa_headers):
        r = requests.get(f"{BASE_URL}/api/admin/email-connections", headers=sa_headers, timeout=15)
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        assert len(data) > 0
        row = data[0]
        # Required fields per spec
        for key in ("tenant_id", "company_name", "slug", "admin_role", "portal_url", "status"):
            assert key in row, f"Missing {key} in row: {row}"
        # Status default must be NOT_CONFIGURED for unconnected tenants
        statuses = {r["status"] for r in data}
        assert "NOT_CONFIGURED" in statuses

    def test_list_forbidden_for_non_super_admin(self):
        # Login as an org admin
        r = requests.post(f"{BASE_URL}/api/auth/login",
                          json={"email": "org-admin@stonewave.example", "password": "Demo@123"},
                          timeout=15)
        assert r.status_code == 200
        tok = r.json().get("token")
        assert tok
        r2 = requests.get(f"{BASE_URL}/api/admin/email-connections",
                          headers={"Authorization": f"Bearer {tok}"}, timeout=15)
        assert r2.status_code == 403


# ─────────────── save / connect / test / delete ───────────────
class TestEmailConnectionsCRUD:
    def test_save_strips_spaces_and_lowercases_email(self, sa_headers, some_tenant_id):
        payload = {
            "gmail_email": "TEST.iter55@GMAIL.com",
            "gmail_app_password": "abcd efgh ijkl mnop",  # spaces must be stripped
            "from_name": "TEST iter55",
        }
        r = requests.put(f"{BASE_URL}/api/admin/email-connections/{some_tenant_id}",
                         headers=sa_headers, json=payload, timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("ok") is True
        assert body.get("status") == "SAVED"
        assert body.get("app_password_set") is True

        # Verify via list that gmail is lowercase and status is SAVED
        listing = requests.get(f"{BASE_URL}/api/admin/email-connections", headers=sa_headers, timeout=15).json()
        row = next(r for r in listing if r["tenant_id"] == some_tenant_id)
        assert row["gmail_email"] == "test.iter55@gmail.com"
        assert row["status"] == "SAVED"
        assert row["app_password_set"] is True

    def test_save_blank_password_preserves_existing(self, sa_headers, some_tenant_id):
        # Re-save without password — must keep existing
        r = requests.put(f"{BASE_URL}/api/admin/email-connections/{some_tenant_id}",
                         headers=sa_headers,
                         json={"gmail_email": "test.iter55@gmail.com", "gmail_app_password": "", "from_name": "TEST iter55"},
                         timeout=15)
        assert r.status_code == 200
        body = r.json()
        assert body.get("app_password_set") is True  # still set

    def test_connect_with_fake_creds_returns_400_and_marks_failed(self, sa_headers, some_tenant_id):
        r = requests.post(f"{BASE_URL}/api/admin/email-connections/{some_tenant_id}/connect",
                          headers=sa_headers, timeout=45)
        # Real Gmail 535 BadCredentials → HTTP 400 with detail
        assert r.status_code == 400, f"Expected 400 but got {r.status_code}: {r.text}"
        detail = r.json().get("detail", "")
        assert "Gmail connection failed" in detail or "535" in detail or "BadCredentials" in detail or "Authentication" in detail

        # Status should now be FAILED
        listing = requests.get(f"{BASE_URL}/api/admin/email-connections", headers=sa_headers, timeout=15).json()
        row = next(r for r in listing if r["tenant_id"] == some_tenant_id)
        assert row["status"] == "FAILED"
        assert row.get("error")

    def test_test_send_rejected_when_not_connected(self, sa_headers, some_tenant_id):
        r = requests.post(f"{BASE_URL}/api/admin/email-connections/{some_tenant_id}/test",
                          headers=sa_headers, json={"to_email": "sink@example.com"}, timeout=15)
        assert r.status_code == 400
        assert "Connect the Gmail" in r.json().get("detail", "")

    def test_delete_config_resets_to_not_configured(self, sa_headers, some_tenant_id):
        r = requests.delete(f"{BASE_URL}/api/admin/email-connections/{some_tenant_id}",
                            headers=sa_headers, timeout=15)
        assert r.status_code == 200
        assert r.json().get("ok") is True

        listing = requests.get(f"{BASE_URL}/api/admin/email-connections", headers=sa_headers, timeout=15).json()
        row = next(r for r in listing if r["tenant_id"] == some_tenant_id)
        assert row["status"] == "NOT_CONFIGURED"
        assert row.get("gmail_email") is None
        assert row.get("app_password_set") is False


# ─────────────── registration → notify field + approve email hook ───────────────
class TestRegistrationNotifications:
    _reg_id = None

    def test_public_register_init_writes_notify_field(self, sa_headers):
        payload = {
            "company_name": "TEST iter55 Notify Co",
            "contact_name": "iter55 Tester",
            "email": f"test-iter55-{int(time.time())}@example.com",
            "phone": "+911234567890",
            "portal": "ORGANIZATION",
            "plan_code": "TRIAL_ORG",
            "billing_cycle": "TRIAL",
        }
        r = requests.post(f"{BASE_URL}/api/public/register/init", json=payload, timeout=30)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("status") == "PENDING_APPROVAL"
        assert body.get("registration_id")
        TestRegistrationNotifications._reg_id = body["registration_id"]

        # Give the notify hook a moment (it's fire-and-forget-ish)
        time.sleep(1.5)

        # Verify notify field exists via SA listing
        r2 = requests.get(f"{BASE_URL}/api/admin/pending-registrations", headers=sa_headers, timeout=15)
        assert r2.status_code == 200
        regs = r2.json()
        our = next((x for x in regs if x.get("id") == body["registration_id"]), None)
        assert our, f"Registration {body['registration_id']} not found in list"
        notify = our.get("notify") or {}
        # user delivery present
        assert "user" in notify, f"notify.user missing — full notify={notify}"
        assert "super_admins" in notify
        # Provider should be mock (SMTP not configured) OR smtp — either proves the pipeline ran
        assert notify["user"].get("provider") in ("mock", "smtp")
        assert isinstance(notify["super_admins"], list)

    def test_approve_registration_still_works_and_cleans_up(self, sa_headers):
        assert TestRegistrationNotifications._reg_id, "No reg id from previous test"
        reg_id = TestRegistrationNotifications._reg_id
        r = requests.post(f"{BASE_URL}/api/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=45)
        # Approve must succeed
        assert r.status_code == 200, f"Approve failed: {r.status_code} {r.text}"
        body = r.json()
        assert body.get("ok") is True or body.get("status") in ("APPROVED", "ACTIVE", "PROVISIONED")

        # Cleanup: delete tenant + registration if endpoint available
        try:
            requests.delete(f"{BASE_URL}/api/admin/pending-registrations/{reg_id}",
                            headers=sa_headers, timeout=15)
        except Exception:
            pass


# ─────────────── regression: normal login flows ───────────────
class TestLoginRegressions:
    @pytest.mark.parametrize("email,password", [
        ("org-admin@stonewave.example", "Demo@123"),
        ("demo-vendor@ceranexus.com", "Demo@123"),
        ("distributor@stonewave.example", "Demo@123"),
    ])
    def test_login_ok(self, email, password):
        r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password}, timeout=15)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data.get("token") or data.get("requires_mfa"), f"Bad login response: {data}"
        if data.get("token"):
            assert data.get("user", {}).get("email") == email
