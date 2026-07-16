"""
Iter-31 backend regression tests.

Covers the fixes:
  1. Fresh registration → SA approve returns 200 + tenant_slug + custom_url + user_email + temp_password
  2. custom_url uses APP_PUBLIC_URL (https://vendor-ceramic-nexus.preview.emergentagent.com), NOT internal *.emergentcf.cloud
  3. Duplicate non-super-admin email → approve re-binds existing user (no E11000 500)
  4. Duplicate SUPER_ADMIN email → approve returns HTTP 400 with the exact detail message
  5. GET /admin/welcome-messages?registration_id=... returns the auto-generated message
  6. POST /admin/welcome-messages/{id}/resend increments resend_count and stamps resent_at/resent_by
  7. Non-SUPER_ADMIN gets 403 on resend
  8. Regression: /platform/public/plans (TRIAL_ORG.trial_config.days=21) + /portal/team strips password_hash + /org/customers loads
"""
import os
import time
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

SA_EMAIL = "admin@projexino.com"
SA_PASS = "Admin@123"
ORG_ADMIN_EMAIL = "org-admin@stonewave.example"
ORG_ADMIN_PASS = "Demo@123"

APP_PUBLIC_URL_EXPECTED = "https://vendor-ceramic-nexus.preview.emergentagent.com"


# ─────────── Session teardown: restore demo org admin (which gets re-bound by TestDuplicateEmailRebind) ───────────
@pytest.fixture(scope="session", autouse=True)
def restore_demo_org_admin_after_session():
    yield
    # Best-effort DB restore so demo login keeps working
    try:
        import asyncio
        from motor.motor_asyncio import AsyncIOMotorClient
        from passlib.context import CryptContext

        client = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
        db = client[os.environ.get("DB_NAME", "test_database")]
        pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")

        async def _restore():
            tenant = await db.tenants.find_one({"slug": "stonewave-buyers"})
            if tenant:
                await db.users.update_one({"email": ORG_ADMIN_EMAIL}, {"$set": {
                    "role": "ORG_ADMIN", "tenant_id": tenant["id"], "tenant_slug": "stonewave-buyers",
                    "password_hash": pwd_ctx.hash(ORG_ADMIN_PASS),
                    "must_change_password": False, "account_status": "APPROVED",
                    "full_name": "Aanya Kapoor",
                }})
            await db.tenants.delete_many({"name": {"$regex": "iter31", "$options": "i"}})
            await db.pending_registrations.delete_many({"email": {"$regex": "bugrepro|iter31", "$options": "i"}})
            await db.welcome_messages.delete_many({"channel_email.to": {"$regex": "bugrepro|iter31", "$options": "i"}})
            await db.users.delete_many({"email": {"$regex": "bugrepro", "$options": "i"}})
        asyncio.get_event_loop().run_until_complete(_restore()) if False else asyncio.run(_restore())
    except Exception as e:
        print(f"[teardown] restore skipped: {e}")


# ─────────── Fixtures ───────────
@pytest.fixture(scope="session")
def sa_token():
    r = requests.post(f"{API}/auth/login", json={"email": SA_EMAIL, "password": SA_PASS}, timeout=15)
    assert r.status_code == 200, f"SA login failed: {r.status_code} {r.text}"
    tok = r.json().get("access_token") or r.json().get("token")
    assert tok
    return tok


@pytest.fixture(scope="session")
def org_admin_token():
    r = requests.post(f"{API}/auth/login", json={"email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_PASS}, timeout=15)
    if r.status_code != 200:
        pytest.skip(f"Org admin login not available: {r.status_code}")
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture
def sa_headers(sa_token):
    return {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}


def _register_trial(email, company="Iter31 Bugrepro Co"):
    """Create a fresh TRIAL_ORG registration (PENDING_APPROVAL)."""
    payload = {
        "portal": "ORGANIZATION",
        "plan_code": "TRIAL_ORG",
        "billing_cycle": "TRIAL",
        "company_name": company,
        "contact_name": "Iter31 Tester",
        "email": email,
        "phone": "+91-9000000000",
    }
    r = requests.post(f"{API}/public/register/init", json=payload, timeout=15)
    assert r.status_code == 200, f"register/init failed: {r.status_code} {r.text}"
    d = r.json()
    assert d["status"] == "PENDING_APPROVAL"
    return d["registration_id"]


# ─────────── Test 1: Fresh approval works ───────────
class TestFreshApproval:
    def test_fresh_registration_and_approve(self, sa_headers):
        email = f"iter31-fresh-{uuid.uuid4().hex[:8]}@bugrepro.example.com"
        reg_id = _register_trial(email)

        r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=20)
        assert r.status_code == 200, f"approve failed: {r.status_code} {r.text}"
        d = r.json()
        assert d.get("ok") is True
        # Response contract
        assert d.get("tenant_slug"), "tenant_slug missing"
        assert d.get("custom_url"), "custom_url missing"
        assert d.get("user_email") == email
        assert d.get("temp_password"), "temp_password missing"
        assert d["temp_password"].startswith("TileSphere@")

    def test_custom_url_uses_public_host(self, sa_headers):
        """Bug fix: custom_url must be APP_PUBLIC_URL, not internal cluster."""
        email = f"iter31-url-{uuid.uuid4().hex[:8]}@bugrepro.example.com"
        reg_id = _register_trial(email, company="Iter31 URL Check Co")

        r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=20)
        assert r.status_code == 200, r.text
        url = r.json()["custom_url"]
        assert url.startswith(APP_PUBLIC_URL_EXPECTED), \
            f"custom_url should start with public host {APP_PUBLIC_URL_EXPECTED} — got {url}"
        assert "emergentcf.cloud" not in url, f"internal cluster hostname leaked: {url}"
        # role slug for ORGANIZATION → org-admin
        assert "/org-admin/login" in url, f"expected org-admin login path in {url}"


# ─────────── Test 2: Duplicate email re-bind (non-SA) ───────────
class TestDuplicateEmailRebind:
    def test_duplicate_non_sa_email_rebinds(self, sa_headers):
        """Approve with an email that already exists as ORG_ADMIN — should succeed (re-bind)."""
        # Register with an email that already exists in db.users (org admin demo user)
        reg_id = _register_trial(ORG_ADMIN_EMAIL, company="Iter31 Rebind Co")
        r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=20)
        # Must NOT throw 500 — should re-bind gracefully
        assert r.status_code == 200, f"re-bind approval failed with {r.status_code}: {r.text}"
        d = r.json()
        assert d.get("user_email") == ORG_ADMIN_EMAIL
        assert d.get("temp_password")
        assert d.get("custom_url", "").startswith(APP_PUBLIC_URL_EXPECTED)


# ─────────── Test 3: SUPER_ADMIN email guard ───────────
class TestSuperAdminGuard:
    def test_super_admin_email_is_guarded(self, sa_headers):
        reg_id = _register_trial(SA_EMAIL, company="Iter31 SA Guard Co")
        r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=20)
        assert r.status_code == 400, f"expected 400 — got {r.status_code}: {r.text}"
        detail = r.json().get("detail", "")
        assert SA_EMAIL in detail
        assert "Super Admin" in detail
        assert "different email" in detail


# ─────────── Test 4: Welcome messages list + resend ───────────
class TestWelcomeMessages:
    _reg_id = None
    _msg_id = None

    def test_setup_approve(self, sa_headers):
        email = f"iter31-wm-{uuid.uuid4().hex[:8]}@bugrepro.example.com"
        reg_id = _register_trial(email, company="Iter31 WelcomeMsg Co")
        r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=20)
        assert r.status_code == 200, r.text
        TestWelcomeMessages._reg_id = reg_id
        TestWelcomeMessages._tmp_pass = r.json()["temp_password"]
        TestWelcomeMessages._custom_url = r.json()["custom_url"]

    def test_list_welcome_message_for_registration(self, sa_headers):
        assert TestWelcomeMessages._reg_id, "setup did not run"
        r = requests.get(f"{API}/admin/welcome-messages",
                         headers=sa_headers,
                         params={"registration_id": TestWelcomeMessages._reg_id},
                         timeout=15)
        assert r.status_code == 200, r.text
        msgs = r.json()
        assert isinstance(msgs, list) and len(msgs) >= 1, "expected at least one welcome message"
        m = msgs[0]
        assert m.get("channel_email"), "channel_email missing"
        ce = m["channel_email"]
        assert ce.get("to")
        assert "Welcome to TileSphere" in ce.get("subject", "")
        body = ce.get("body", "")
        assert TestWelcomeMessages._custom_url in body, "custom_url not in email body"
        assert TestWelcomeMessages._tmp_pass in body, "temp_password not in email body"
        assert "trial" in body.lower(), "trial line missing"
        TestWelcomeMessages._msg_id = m["id"]

    def test_resend_increments_counters(self, sa_headers):
        assert TestWelcomeMessages._msg_id, "prev test skipped"
        r1 = requests.post(f"{API}/admin/welcome-messages/{TestWelcomeMessages._msg_id}/resend",
                           headers=sa_headers, timeout=15)
        assert r1.status_code == 200, r1.text
        assert r1.json().get("ok") is True
        c1 = r1.json().get("resend_count")
        assert isinstance(c1, int) and c1 >= 1

        r2 = requests.post(f"{API}/admin/welcome-messages/{TestWelcomeMessages._msg_id}/resend",
                           headers=sa_headers, timeout=15)
        assert r2.status_code == 200
        assert r2.json().get("resend_count") == c1 + 1

        # Verify persisted fields via list
        rlist = requests.get(f"{API}/admin/welcome-messages",
                             headers=sa_headers,
                             params={"registration_id": TestWelcomeMessages._reg_id},
                             timeout=15)
        m = rlist.json()[0]
        assert m.get("resent_at")
        assert m.get("resent_by") == SA_EMAIL
        assert m.get("resend_count") == c1 + 1

    def test_non_sa_forbidden_on_resend(self, org_admin_token):
        assert TestWelcomeMessages._msg_id, "prev test skipped"
        r = requests.post(f"{API}/admin/welcome-messages/{TestWelcomeMessages._msg_id}/resend",
                          headers={"Authorization": f"Bearer {org_admin_token}"}, timeout=15)
        assert r.status_code in (401, 403), f"expected 401/403 for org admin — got {r.status_code}: {r.text}"


# ─────────── Test 5: Regressions ───────────
class TestRegression:
    def test_public_plans_trial_org_days_21(self):
        r = requests.get(f"{API}/platform/public/plans", timeout=15)
        assert r.status_code == 200
        plans = r.json()
        trial_org = next((p for p in plans if p.get("code") == "TRIAL_ORG"), None)
        assert trial_org, "TRIAL_ORG plan missing"
        tc = trial_org.get("trial_config") or {}
        assert tc.get("mode") == "days"
        assert tc.get("days") == 21, f"trial_config.days should be canonical 21 — got {tc.get('days')}"

    def test_portal_team_strips_password_hash(self, org_admin_token):
        r = requests.get(f"{API}/portal/team",
                         headers={"Authorization": f"Bearer {org_admin_token}"}, timeout=15)
        if r.status_code == 404:
            pytest.skip("/portal/team not available for this token")
        assert r.status_code == 200, r.text
        members = r.json()
        for m in members:
            assert "password_hash" not in m, f"password_hash leaked in {m.get('email')}"

    def test_org_customers_loads(self, org_admin_token):
        r = requests.get(f"{API}/org/customers",
                         headers={"Authorization": f"Bearer {org_admin_token}"}, timeout=15)
        assert r.status_code in (200, 404), f"/org/customers unexpected {r.status_code}: {r.text}"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
