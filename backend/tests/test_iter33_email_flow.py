"""iter-33 backend tests: branded email template + SMTP settings + approval delivery.

Covers:
- /api/admin/email-settings GET/PUT/test (Super Admin only)
- SMTP secret preservation on blank re-PUT
- /public/register/init → /admin/pending-registrations/{id}/approve emits email_delivery
- welcome_messages.channel_email.html contains brand markers + applicant fields
- /admin/welcome-messages/{id}/resend increments resend_count + last_delivery
- 403 for non-super-admin on all email-settings endpoints
- Cleans up any TEST_ prefixed pending_registrations / tenants / users at teardown

IMPORTANT: We deliberately use bogus SMTP creds so nothing is sent to real Gmail.
"""
from __future__ import annotations

import os
import uuid
import time
import pytest
import requests
from pymongo import MongoClient

def _read_env(path: str, key: str) -> str | None:
    try:
        with open(path, "r") as f:
            for line in f:
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip()
    except FileNotFoundError:
        return None
    return None


BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL")
            or _read_env("/app/frontend/.env", "REACT_APP_BACKEND_URL")
            or "").rstrip("/")
assert BASE_URL, "REACT_APP_BACKEND_URL is required (frontend/.env)"

MONGO_URL = (os.environ.get("MONGO_URL")
             or _read_env("/app/backend/.env", "MONGO_URL")
             or "mongodb://localhost:27017").strip('"')
DB_NAME = (os.environ.get("DB_NAME")
           or _read_env("/app/backend/.env", "DB_NAME")
           or "test_database").strip('"')


def _mongo_db():
    return MongoClient(MONGO_URL).get_database(DB_NAME)


def _reset_smtp_in_db():
    """Directly remove the SMTP config doc so tests get a truly-clean slate."""
    try:
        _mongo_db().smtp_configs.delete_many({"key": "active"})
    except Exception as e:
        print(f"[iter33] mongo cleanup skipped: {e}")
SUPER_EMAIL = "admin@projexino.com"
SUPER_PASSWORD = "Admin@123"
ORG_ADMIN_EMAIL = "org-admin@stonewave.example"
ORG_ADMIN_PASSWORD = "Demo@123"

# Track resources created so cleanup can find them.
_created_emails: list[str] = []


# ── Fixtures ──────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def super_token() -> str:
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": SUPER_EMAIL, "password": SUPER_PASSWORD}, timeout=15)
    assert r.status_code == 200, f"SA login failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("token")
    assert tok
    return tok


@pytest.fixture(scope="module")
def org_admin_token() -> str:
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_PASSWORD}, timeout=15)
    if r.status_code != 200:
        pytest.skip(f"Org-admin login unavailable: {r.status_code}")
    return r.json().get("token")


@pytest.fixture(scope="module")
def sa_client(super_token) -> requests.Session:
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {super_token}",
                      "Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def orig_smtp_cfg(sa_client):
    """Snapshot the current SMTP config so we can restore it after this module runs."""
    r = sa_client.get(f"{BASE_URL}/api/admin/email-settings", timeout=10)
    assert r.status_code == 200
    return r.json()


@pytest.fixture(scope="module", autouse=True)
def _cleanup(sa_client, orig_smtp_cfg):
    """After all tests, reset SMTP config + delete TEST_ / iter33 records."""
    yield
    # Reset SMTP settings so the environment stays MOCKED for other tests.
    _reset_smtp_in_db()
    # Delete anything we created (best effort via direct Mongo).
    try:
        db = _mongo_db()
        db.pending_registrations.delete_many({"email": {"$regex": "^iter33_"}})
        # Look up tenants created and cascade-delete users + welcome messages
        tenants = list(db.tenants.find({"name": {"$regex": "^TEST_iter33_"}}, {"id": 1}))
        tid_list = [t["id"] for t in tenants]
        if tid_list:
            db.users.delete_many({"tenant_id": {"$in": tid_list}})
            db.welcome_messages.delete_many({"tenant_id": {"$in": tid_list}})
            db.tenants.delete_many({"id": {"$in": tid_list}})
    except Exception as e:
        print(f"[iter33] final cleanup failed: {e}")


# ── Section A: /api/admin/email-settings (RBAC + secret preservation) ─────
class TestEmailSettingsRBAC:
    def test_non_super_admin_forbidden_get(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/email-settings",
                         headers={"Authorization": f"Bearer {org_admin_token}"}, timeout=10)
        assert r.status_code == 403, f"expected 403, got {r.status_code} → {r.text[:200]}"

    def test_non_super_admin_forbidden_put(self, org_admin_token):
        r = requests.put(f"{BASE_URL}/api/admin/email-settings",
                         headers={"Authorization": f"Bearer {org_admin_token}",
                                  "Content-Type": "application/json"},
                         json={"smtp_host": "smtp.example.com"}, timeout=10)
        assert r.status_code == 403

    def test_unauthenticated_rejected(self):
        r = requests.get(f"{BASE_URL}/api/admin/email-settings", timeout=10)
        assert r.status_code in (401, 403)


class TestEmailSettingsSecretFlow:
    @classmethod
    def setup_class(cls):
        # Fresh slate so "PUT without password" truly means no saved secret
        _reset_smtp_in_db()

    def test_get_returns_expected_shape(self, sa_client):
        r = sa_client.get(f"{BASE_URL}/api/admin/email-settings", timeout=10)
        assert r.status_code == 200
        data = r.json()
        # Shape assertions (fields required by the review request)
        for key in ("smtp_password_set", "ready", "smtp_port", "from_name", "use_tls"):
            assert key in data, f"missing key: {key}"
        # Password itself must never be returned
        assert "smtp_password" not in data
        assert isinstance(data["ready"], bool)

    def test_put_without_password_stays_not_ready(self, sa_client):
        r = sa_client.put(f"{BASE_URL}/api/admin/email-settings", json={
            "enabled": True, "smtp_host": "smtp.gmail.com", "smtp_port": 587,
            "smtp_user": "test@x.com", "smtp_password": "",
            "from_email": "noreply@x.com", "from_name": "TileSphere", "use_tls": True,
        }, timeout=10)
        assert r.status_code == 200
        j = r.json()
        assert j.get("ok") is True
        # No password saved yet → not ready
        assert j.get("ready") is False

    def test_put_with_password_flips_ready_true(self, sa_client):
        r = sa_client.put(f"{BASE_URL}/api/admin/email-settings", json={
            "enabled": True, "smtp_host": "smtp.gmail.com", "smtp_port": 587,
            "smtp_user": "test@x.com", "smtp_password": "abcd",
            "from_email": "noreply@x.com", "from_name": "TileSphere", "use_tls": True,
        }, timeout=10)
        assert r.status_code == 200
        assert r.json().get("ready") is True

        # GET reflects ready + password_set true
        g = sa_client.get(f"{BASE_URL}/api/admin/email-settings", timeout=10).json()
        assert g["ready"] is True
        assert g["smtp_password_set"] is True

    def test_blank_password_on_later_put_preserves_secret(self, sa_client):
        # Leaving smtp_password blank must NOT wipe the previously saved value
        r = sa_client.put(f"{BASE_URL}/api/admin/email-settings", json={
            "enabled": True, "smtp_host": "smtp.gmail.com", "smtp_port": 587,
            "smtp_user": "test@x.com", "smtp_password": "",  # blank
            "from_email": "noreply@x.com", "from_name": "TileSphere Prod", "use_tls": True,
        }, timeout=10)
        assert r.status_code == 200
        assert r.json().get("ready") is True, "Blank password wipe: previously saved secret was dropped!"

        g = sa_client.get(f"{BASE_URL}/api/admin/email-settings", timeout=10).json()
        assert g["smtp_password_set"] is True
        assert g["ready"] is True
        assert g.get("from_name") == "TileSphere Prod"  # other fields updated

    def test_test_endpoint_502_when_ready_but_creds_bad(self, sa_client):
        # We are 'ready' with garbage creds (smtp.gmail.com + abcd) — real send must fail.
        r = sa_client.post(f"{BASE_URL}/api/admin/email-settings/test",
                           json={"to_email": "iter33-drop@example.com"}, timeout=30)
        assert r.status_code == 502, f"expected 502 SMTP-fail, got {r.status_code} → {r.text[:200]}"
        # NOTE: The ingress (Cloudflare) replaces the JSON body of 5xx origin responses with its
        # own branded error page, so we can't assert on r.text here. The status code is the
        # contract. Backend logs confirmed the underlying SMTP 535 from Gmail rejected creds.

    def test_test_endpoint_400_when_not_ready(self, sa_client):
        # Reset to not-ready: enabled=False (also clears out ready via _smtp_ready)
        r = sa_client.put(f"{BASE_URL}/api/admin/email-settings", json={
            "enabled": False, "smtp_host": None, "smtp_port": 587,
            "smtp_user": None, "smtp_password": "",  # keep blank; enabled=False forces not-ready
            "from_email": None, "from_name": "TileSphere", "use_tls": True,
        }, timeout=10)
        assert r.status_code == 200
        assert r.json().get("ready") is False

        t = sa_client.post(f"{BASE_URL}/api/admin/email-settings/test",
                           json={"to_email": "iter33-drop@example.com"}, timeout=15)
        assert t.status_code == 400, f"expected 400 not-configured, got {t.status_code}"


# ── Section B: approval → welcome email HTML ──────────────────────────────
class TestApprovalEmailFlow:
    """Uses the MOCK path (SMTP not ready) and verifies the branded HTML is stored."""

    def _make_reg(self) -> dict:
        uniq = uuid.uuid4().hex[:8]
        payload = {
            "portal": "ORGANIZATION",
            "plan_code": "TRIAL_ORG",
            "billing_cycle": "TRIAL",
            "company_name": f"TEST_iter33_{uniq}_Co",
            "contact_name": f"Iter33 Tester {uniq}",
            "email": f"iter33_{uniq}@example.com",
            "phone": "+919999999999",
            "trial_mode": "days", "trial_days": 14,
        }
        r = requests.post(f"{BASE_URL}/api/public/register/init", json=payload, timeout=20)
        assert r.status_code == 200, f"register/init failed: {r.status_code} {r.text[:200]}"
        j = r.json()
        assert j.get("status") == "PENDING_APPROVAL"
        _created_emails.append(payload["email"])
        return {"payload": payload, "reg_id": j["registration_id"]}

    def test_approve_returns_email_delivery_mock(self, sa_client):
        # Force MOCK: ensure SMTP is disabled
        sa_client.put(f"{BASE_URL}/api/admin/email-settings", json={
            "enabled": False, "smtp_host": None, "smtp_port": 587,
            "smtp_user": None, "smtp_password": "",
            "from_email": None, "from_name": "TileSphere", "use_tls": True,
        }, timeout=10)

        ctx = self._make_reg()
        reg_id = ctx["reg_id"]
        pl = ctx["payload"]

        # Approve
        r = sa_client.post(
            f"{BASE_URL}/api/admin/pending-registrations/{reg_id}/approve",
            json={}, timeout=30,
        )
        assert r.status_code == 200, f"approve failed: {r.status_code} {r.text[:300]}"
        j = r.json()
        assert j.get("ok") is True
        assert "email_delivery" in j, "approve response missing email_delivery"
        delivery = j["email_delivery"]
        assert delivery.get("provider") == "mock"
        assert delivery.get("sent") is False
        # Return contract sanity
        assert j.get("tenant_id") and j.get("custom_url") and j.get("temp_password")

        # Look up the welcome_messages record and verify HTML
        wm_list = sa_client.get(
            f"{BASE_URL}/api/admin/welcome-messages",
            params={"registration_id": reg_id}, timeout=15,
        ).json()
        assert isinstance(wm_list, list) and len(wm_list) >= 1, "no welcome_messages doc created"
        wm = wm_list[0]
        ce = wm.get("channel_email") or {}
        html = ce.get("html") or ""
        assert html, "channel_email.html is missing"
        # Brand markers
        assert "TileSphere" in html
        # Tagline case-insensitive check (template uppercases via CSS but text is literal)
        assert "Projexino" in html or "PROJEXINO" in html
        assert "A Projexino Product" in html or "A PROJEXINO PRODUCT" in html.upper()
        # Applicant + creds must render into the HTML
        assert pl["contact_name"] in html
        assert pl["company_name"] in html
        assert pl["email"] in html
        assert j["temp_password"] in html
        assert j["custom_url"] in html

    def test_resend_in_mock_mode_increments_counter(self, sa_client):
        # Ensure at least one welcome message exists (create fresh reg + approve)
        ctx = self._make_reg()
        r = sa_client.post(
            f"{BASE_URL}/api/admin/pending-registrations/{ctx['reg_id']}/approve",
            json={}, timeout=30,
        )
        assert r.status_code == 200
        wm = sa_client.get(f"{BASE_URL}/api/admin/welcome-messages",
                            params={"registration_id": ctx["reg_id"]}, timeout=15).json()[0]
        msg_id = wm["id"]

        # Resend twice — count must $inc
        r1 = sa_client.post(f"{BASE_URL}/api/admin/welcome-messages/{msg_id}/resend", timeout=15)
        assert r1.status_code == 200
        j1 = r1.json()
        assert j1.get("ok") is True
        assert j1["delivery"]["provider"] == "mock"
        assert j1["delivery"]["sent"] is False
        c1 = j1.get("resend_count", 0)

        r2 = sa_client.post(f"{BASE_URL}/api/admin/welcome-messages/{msg_id}/resend", timeout=15)
        assert r2.status_code == 200
        c2 = r2.json().get("resend_count", 0)
        assert c2 == c1 + 1, f"resend_count did not $inc (was {c1}, now {c2})"

    def test_resend_when_smtp_ready_but_bad_returns_ok_with_error(self, sa_client):
        # Create and approve a reg while MOCK (so message already stored w/ html), then
        # flip SMTP ready with bad creds, then resend — should return ok=true + sent=false + error.
        ctx = self._make_reg()
        r = sa_client.post(
            f"{BASE_URL}/api/admin/pending-registrations/{ctx['reg_id']}/approve",
            json={}, timeout=30,
        )
        assert r.status_code == 200
        wm = sa_client.get(f"{BASE_URL}/api/admin/welcome-messages",
                            params={"registration_id": ctx["reg_id"]}, timeout=15).json()[0]
        msg_id = wm["id"]

        # Flip SMTP ready with intentionally bad creds
        sa_client.put(f"{BASE_URL}/api/admin/email-settings", json={
            "enabled": True, "smtp_host": "smtp.gmail.com", "smtp_port": 587,
            "smtp_user": "iter33-bad@example.com", "smtp_password": "wrong-password",
            "from_email": "iter33-bad@example.com", "from_name": "TileSphere Test",
            "use_tls": True,
        }, timeout=10)
        g = sa_client.get(f"{BASE_URL}/api/admin/email-settings", timeout=10).json()
        assert g["ready"] is True

        r = sa_client.post(f"{BASE_URL}/api/admin/welcome-messages/{msg_id}/resend", timeout=45)
        assert r.status_code == 200, f"resend must remain 200 for UI display, got {r.status_code}"
        j = r.json()
        assert j.get("ok") is True
        d = j.get("delivery") or {}
        assert d.get("provider") == "smtp"
        assert d.get("sent") is False
        assert d.get("error"), "delivery.error should be populated on SMTP failure"


# ── Section C: regression sanity ─────────────────────────────────────────
class TestRegressionSanity:
    def test_portal_team_ok(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/portal/team",
                         headers={"Authorization": f"Bearer {org_admin_token}"}, timeout=10)
        # 200 or 403 (if role scope restricts) — must NOT be 5xx
        assert r.status_code < 500, f"portal/team crashed: {r.status_code} {r.text[:200]}"

    def test_public_plans_ok(self):
        r = requests.get(f"{BASE_URL}/api/platform/public/plans", timeout=10)
        assert r.status_code == 200
        assert isinstance(r.json(), list) and len(r.json()) > 0

    def test_super_admin_login_still_works(self):
        r = requests.post(f"{BASE_URL}/api/auth/login",
                          json={"email": SUPER_EMAIL, "password": SUPER_PASSWORD}, timeout=15)
        assert r.status_code == 200
        assert r.json().get("token")
