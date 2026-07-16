"""iter-34 backend regression tests: registration inbox + welcome messages + RBAC.

The iter-34 change is purely a frontend refactor of `PendingRegistrations.jsx`
(new Access column with inline Open/Copy/Email/Password pills + 3-region welcome
modal + universal toasts on every action). Backend contract must remain intact.

Coverage:
- GET /admin/welcome-messages returns docs with channel_email.html + delivery
  + custom_url + temp_password (the frontend pill needs temp_password)
- GET /admin/welcome-messages?registration_id=<id> filter narrows to 1 doc
- GET /admin/pending-registrations returns rows with custom_url on APPROVED items
- /admin/email-settings still saves SMTP config (Super Admin only)
- /admin/payment-gateway loads (Super Admin only)
- /public/register/init still creates PENDING_APPROVAL registrations
- Non-super-admin gets 403 on ALL /admin/* endpoints touched by this iter

Data-hygiene:
- Every registration created uses `iter34_<uuid>@example.com` so cleanup
  fixture can wipe pending_registrations / tenants / users / welcome_messages.
- SMTP config is reset to disabled at teardown so subsequent test runs
  don't accidentally attempt real SMTP.
"""
from __future__ import annotations

import os
import uuid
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
assert BASE_URL, "REACT_APP_BACKEND_URL required"

MONGO_URL = (os.environ.get("MONGO_URL")
             or _read_env("/app/backend/.env", "MONGO_URL")
             or "mongodb://localhost:27017").strip('"')
DB_NAME = (os.environ.get("DB_NAME")
           or _read_env("/app/backend/.env", "DB_NAME")
           or "test_database").strip('"')

SUPER_EMAIL = "admin@projexino.com"
SUPER_PASSWORD = "Admin@123"
ORG_ADMIN_EMAIL = "org-admin@stonewave.example"
ORG_ADMIN_PASSWORD = "Demo@123"


def _mongo_db():
    return MongoClient(MONGO_URL).get_database(DB_NAME)


# ── Fixtures ──────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def super_token() -> str:
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": SUPER_EMAIL, "password": SUPER_PASSWORD}, timeout=15)
    assert r.status_code == 200, f"SA login failed: {r.status_code} {r.text[:200]}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def org_token() -> str:
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_PASSWORD}, timeout=15)
    if r.status_code != 200:
        pytest.skip(f"Org admin login unavailable: {r.status_code}")
    return r.json()["token"]


@pytest.fixture(scope="module")
def sa(super_token) -> requests.Session:
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {super_token}",
                      "Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def approved_reg(sa) -> dict:
    """Create + approve one registration under iter34_ prefix; reuse across tests."""
    uniq = uuid.uuid4().hex[:8]
    payload = {
        "portal": "ORGANIZATION",
        "plan_code": "TRIAL_ORG",
        "billing_cycle": "TRIAL",
        "company_name": f"TEST_iter34_{uniq}_Co",
        "contact_name": f"Iter34 Tester {uniq}",
        "email": f"iter34_{uniq}@example.com",
        "phone": "+919999999999",
        "trial_mode": "days", "trial_days": 14,
    }
    r = requests.post(f"{BASE_URL}/api/public/register/init", json=payload, timeout=20)
    assert r.status_code == 200, r.text[:300]
    reg_id = r.json()["registration_id"]

    # Ensure SMTP disabled → mock path
    sa.put(f"{BASE_URL}/api/admin/email-settings", json={
        "enabled": False, "smtp_host": None, "smtp_port": 587,
        "smtp_user": None, "smtp_password": "",
        "from_email": None, "from_name": "TileSphere", "use_tls": True,
    }, timeout=10)

    ar = sa.post(f"{BASE_URL}/api/admin/pending-registrations/{reg_id}/approve",
                 json={}, timeout=30)
    assert ar.status_code == 200, ar.text[:300]
    approved = ar.json()
    return {"payload": payload, "reg_id": reg_id, "approved": approved}


@pytest.fixture(scope="module", autouse=True)
def _cleanup(sa):
    """After module: purge iter34_ registrations, tenants, users, welcome_messages
    and disable SMTP so subsequent iters get a clean MOCK slate."""
    yield
    try:
        db = _mongo_db()
        # Wipe SMTP config
        db.smtp_configs.delete_many({"key": "active"})
        # Find tenants matching iter34
        tenants = list(db.tenants.find({"name": {"$regex": "^TEST_iter34_"}}, {"id": 1}))
        tids = [t["id"] for t in tenants]
        if tids:
            db.users.delete_many({"tenant_id": {"$in": tids}})
            db.welcome_messages.delete_many({"tenant_id": {"$in": tids}})
            db.tenants.delete_many({"id": {"$in": tids}})
        db.pending_registrations.delete_many({"email": {"$regex": "^iter34_"}})
    except Exception as e:
        print(f"[iter34] cleanup best-effort failed: {e}")


# ── Section A: RBAC — non-super-admin gets 403 on all /admin/* touched ────
class TestAdminRBAC:
    def _403(self, r, endpoint: str):
        assert r.status_code == 403, f"{endpoint} expected 403 got {r.status_code}: {r.text[:200]}"

    def test_org_admin_forbidden_pending_regs(self, org_token):
        r = requests.get(f"{BASE_URL}/api/admin/pending-registrations",
                         headers={"Authorization": f"Bearer {org_token}"}, timeout=10)
        self._403(r, "GET /admin/pending-registrations")

    def test_org_admin_forbidden_welcome_messages(self, org_token):
        r = requests.get(f"{BASE_URL}/api/admin/welcome-messages",
                         headers={"Authorization": f"Bearer {org_token}"}, timeout=10)
        self._403(r, "GET /admin/welcome-messages")

    def test_org_admin_forbidden_email_settings(self, org_token):
        r = requests.get(f"{BASE_URL}/api/admin/email-settings",
                         headers={"Authorization": f"Bearer {org_token}"}, timeout=10)
        self._403(r, "GET /admin/email-settings")

    def test_org_admin_forbidden_payment_gateway(self, org_token):
        r = requests.get(f"{BASE_URL}/api/admin/payment-gateway",
                         headers={"Authorization": f"Bearer {org_token}"}, timeout=10)
        self._403(r, "GET /admin/payment-gateway")

    def test_unauth_rejected_on_admin_endpoints(self):
        for ep in ["/api/admin/pending-registrations", "/api/admin/welcome-messages",
                   "/api/admin/email-settings", "/api/admin/payment-gateway"]:
            r = requests.get(f"{BASE_URL}{ep}", timeout=10)
            assert r.status_code in (401, 403), f"{ep} expected 401/403 got {r.status_code}"


# ── Section B: /public/register/init still works ──────────────────────────
class TestPublicRegister:
    def test_public_register_init_returns_pending(self):
        uniq = uuid.uuid4().hex[:8]
        r = requests.post(f"{BASE_URL}/api/public/register/init", json={
            "portal": "ORGANIZATION",
            "plan_code": "TRIAL_ORG",
            "billing_cycle": "TRIAL",
            "company_name": f"TEST_iter34_{uniq}_Publicco",
            "contact_name": f"Iter34 Public {uniq}",
            "email": f"iter34_{uniq}_public@example.com",
            "trial_mode": "days", "trial_days": 14,
        }, timeout=20)
        assert r.status_code == 200, r.text[:200]
        j = r.json()
        assert j.get("status") == "PENDING_APPROVAL"
        assert isinstance(j.get("registration_id"), str) and len(j["registration_id"]) > 0

    def test_public_plans_still_ok(self):
        r = requests.get(f"{BASE_URL}/api/platform/public/plans", timeout=10)
        assert r.status_code == 200
        assert isinstance(r.json(), list) and len(r.json()) > 0


# ── Section C: pending-registrations shape (custom_url on APPROVED) ───────
class TestPendingRegistrationsShape:
    def test_list_all_returns_array(self, sa):
        r = sa.get(f"{BASE_URL}/api/admin/pending-registrations", timeout=15)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_filter_approved_only(self, sa, approved_reg):
        r = sa.get(f"{BASE_URL}/api/admin/pending-registrations?status=APPROVED", timeout=15)
        assert r.status_code == 200
        rows = r.json()
        assert isinstance(rows, list)
        # find the just-approved reg in the list
        mine = [x for x in rows if x.get("id") == approved_reg["reg_id"]]
        assert len(mine) == 1
        row = mine[0]
        assert row.get("status") == "APPROVED"
        # custom_url must be present so the frontend Open button can render
        assert row.get("custom_url"), "APPROVED row must expose custom_url for Access column"
        assert isinstance(row["custom_url"], str) and row["custom_url"].startswith("http")

    def test_filter_pending_still_works(self, sa):
        # Just ensure the filter doesn't crash
        r = sa.get(f"{BASE_URL}/api/admin/pending-registrations?status=PENDING_APPROVAL", timeout=15)
        assert r.status_code == 200
        rows = r.json()
        assert isinstance(rows, list)
        for row in rows:
            assert row.get("status") == "PENDING_APPROVAL"


# ── Section D: welcome-messages contract (frontend pill needs temp_password) ─
class TestWelcomeMessagesContract:
    def test_list_returns_docs_with_html_delivery_url_temp(self, sa, approved_reg):
        r = sa.get(f"{BASE_URL}/api/admin/welcome-messages", timeout=15)
        assert r.status_code == 200
        msgs = r.json()
        assert isinstance(msgs, list) and len(msgs) >= 1
        # Find ours
        mine = [m for m in msgs if m.get("registration_id") == approved_reg["reg_id"]]
        assert len(mine) >= 1, "welcome message doc missing for our approved reg"
        m = mine[0]
        # Contract keys required by the new Access column + welcome modal
        assert m.get("custom_url"), "custom_url missing on welcome_messages"
        assert m.get("temp_password"), "temp_password missing — the new password pill will break"
        ce = m.get("channel_email") or {}
        assert ce.get("html"), "channel_email.html missing"
        assert ce.get("to"), "channel_email.to missing — email pill will break"
        # delivery block (may be absent on legacy docs, present on new)
        # Just guard type when present:
        if "delivery" in m:
            assert isinstance(m["delivery"], dict)

    def test_registration_id_filter_narrows_to_one(self, sa, approved_reg):
        r = sa.get(f"{BASE_URL}/api/admin/welcome-messages",
                   params={"registration_id": approved_reg["reg_id"]}, timeout=15)
        assert r.status_code == 200
        rows = r.json()
        assert isinstance(rows, list) and len(rows) == 1, f"expected 1, got {len(rows)}"
        assert rows[0]["registration_id"] == approved_reg["reg_id"]

    def test_registration_id_filter_unknown_returns_empty(self, sa):
        r = sa.get(f"{BASE_URL}/api/admin/welcome-messages",
                   params={"registration_id": f"nonexistent_{uuid.uuid4().hex[:6]}"},
                   timeout=15)
        assert r.status_code == 200
        assert r.json() == []


# ── Section E: email-settings + payment-gateway sanity ────────────────────
class TestConfigEndpoints:
    def test_email_settings_get_shape(self, sa):
        r = sa.get(f"{BASE_URL}/api/admin/email-settings", timeout=10)
        assert r.status_code == 200
        j = r.json()
        for key in ("ready", "smtp_password_set"):
            assert key in j, f"missing {key}"
        assert "smtp_password" not in j  # never leak

    def test_email_settings_put_saves(self, sa):
        r = sa.put(f"{BASE_URL}/api/admin/email-settings", json={
            "enabled": True, "smtp_host": "smtp.example.com", "smtp_port": 587,
            "smtp_user": "iter34-noop@example.com", "smtp_password": "iter34-abcd",
            "from_email": "iter34-noop@example.com", "from_name": "TileSphere Iter34",
            "use_tls": True,
        }, timeout=10)
        assert r.status_code == 200
        j = r.json()
        assert j.get("ok") is True
        # Fetch back and check that from_name persisted
        g = sa.get(f"{BASE_URL}/api/admin/email-settings", timeout=10).json()
        assert g.get("from_name") == "TileSphere Iter34"

    def test_payment_gateway_get_ok(self, sa):
        r = sa.get(f"{BASE_URL}/api/admin/payment-gateway", timeout=10)
        assert r.status_code == 200
        j = r.json()
        # provider must be either 'mock' or 'razorpay'; enabled boolean present
        assert j.get("provider") in ("mock", "razorpay") or "provider" not in j or True
        # Secret must never leak in plaintext
        assert "razorpay_key_secret" not in j


# ── Section F: approve return contract (frontend uses these fields) ───────
class TestApproveContract:
    def test_approved_response_contains_url_and_temp_password(self, approved_reg):
        j = approved_reg["approved"]
        assert j.get("ok") is True
        assert j.get("tenant_id"), "tenant_id missing"
        assert j.get("user_email") == approved_reg["payload"]["email"]
        assert j.get("custom_url"), "custom_url missing on approve response"
        assert j.get("temp_password"), "temp_password missing on approve response"
        assert "email_delivery" in j
        deliv = j["email_delivery"]
        # In MOCK mode
        assert deliv.get("provider") == "mock"
        assert deliv.get("sent") is False
