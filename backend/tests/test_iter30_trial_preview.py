"""Iter-30 backend tests: SA-defined trial duration auto-pickup by /public/register/init.

Focus:
  * Plan card metrics data: users / features count / trial_config.days present in public plans.
  * PUT /admin/platform-plans/TRIAL_ORG/trial-config with days=45 → subsequent /public/register/init
    on TRIAL_ORG (no client trial_mode/days/start/end) returns trial_days=45.
  * PUT with mode='date_range' start='2026-02-01T00:00:00Z' end='2026-03-15T00:00:00Z' → init returns
    trial_days=42 AND trial_end='2026-03-15T00:00:00Z' (span honored).
  * Trial submission with no trial fields in the body succeeds (user no longer picks duration).
  * Regressions: paid MONTHLY → PENDING_PAYMENT + mock create-order/verify still work;
    /api/portal/team strips password_hash.
  * Deterministic teardown: resets TRIAL_ORG trial_config back to {mode:'days', days:21, presets:[14,21,30]}.
"""
import os
import uuid
import pytest
import requests


def _read_backend_url():
    v = os.environ.get("REACT_APP_BACKEND_URL")
    if v:
        return v.rstrip("/")
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.strip().startswith("REACT_APP_BACKEND_URL="):
                return line.strip().split("=", 1)[1].rstrip("/")
    return ""


BASE = _read_backend_url()
assert BASE, "REACT_APP_BACKEND_URL not set"
API = f"{BASE}/api"

SA_EMAIL = "admin@projexino.com"
SA_PASS = "Admin@123"
ORG_ADMIN_EMAIL = "org-admin@stonewave.example"
ORG_ADMIN_PASS = "Demo@123"
VENDOR_ADMIN_EMAIL = "demo-vendor@ceranexus.com"
VENDOR_ADMIN_PASS = "Demo@123"


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=15)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="session")
def sa_headers():
    tok = _login(SA_EMAIL, SA_PASS)
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


@pytest.fixture(scope="session")
def vendor_admin_headers():
    tok = _login(VENDOR_ADMIN_EMAIL, VENDOR_ADMIN_PASS)
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


@pytest.fixture(scope="session", autouse=True)
def _reset_trial_config_at_end(sa_headers):
    """Ensures the TRIAL_ORG trial_config is reset to canonical days=21 after the run."""
    yield
    requests.put(
        f"{API}/admin/platform-plans/TRIAL_ORG/trial-config",
        headers=sa_headers,
        json={"mode": "days", "days": 21, "presets": [14, 21, 30]},
        timeout=15,
    )


# ────────────────────── Plan-card metrics data ──────────────────────
class TestPublicPlansMetrics:
    def test_trial_org_has_users_features_trial_days(self):
        r = requests.get(f"{API}/platform/public/plans", timeout=15)
        assert r.status_code == 200
        plans = {p["code"]: p for p in r.json()}
        assert "TRIAL_ORG" in plans and "BASIC" in plans

        trial = plans["TRIAL_ORG"]
        # Users (max_users_default OR trial_max_users) present
        users = trial.get("max_users_default") or trial.get("trial_max_users")
        assert users == 5, f"TRIAL_ORG expected 5 users, got {users}"
        # Features count == 5 per spec
        assert isinstance(trial.get("features"), list)
        assert len(trial["features"]) == 5, f"TRIAL_ORG features=5 expected, got {len(trial['features'])}"
        # Trial days available (from trial_config)
        tc = trial.get("trial_config") or {}
        assert (tc.get("days") or trial.get("trial_days")), "TRIAL_ORG must have trial days"

    def test_basic_has_10_users_5_processes(self):
        r = requests.get(f"{API}/platform/public/plans", timeout=15)
        plans = {p["code"]: p for p in r.json()}
        basic = plans["BASIC"]
        assert basic.get("max_users_default") == 10
        assert len(basic.get("features") or []) == 5
        assert not basic.get("is_trial")


# ─────────── SA trial_config auto-pickup (days mode) ────────────
class TestSAConfiguredTrialDaysMode:
    def test_days_45_flows_to_register_init(self, sa_headers):
        # Set trial_config to days=45
        put = requests.put(
            f"{API}/admin/platform-plans/TRIAL_ORG/trial-config",
            headers=sa_headers,
            json={"mode": "days", "days": 45, "presets": [14, 21, 30]},
            timeout=15,
        )
        assert put.status_code == 200, put.text
        assert put.json()["days"] == 45

        # POST init with NO trial fields in body — server must use plan.trial_config.days
        r = requests.post(f"{API}/public/register/init", json={
            "portal": "ORGANIZATION",
            "plan_code": "TRIAL_ORG",
            "billing_cycle": "TRIAL",
            "company_name": f"TEST_iter30_days45_{uuid.uuid4().hex[:6]}",
            "contact_name": "Iter30 Tester",
            "email": f"TEST_iter30_d45_{uuid.uuid4().hex[:8]}@example.com",
        }, timeout=15)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["is_trial"] is True
        assert j["trial_days"] == 45, j
        assert j["status"] == "PENDING_APPROVAL"


# ─────────── SA trial_config auto-pickup (date_range mode) ────────────
class TestSAConfiguredTrialDateRangeMode:
    def test_date_range_flows_to_register_init(self, sa_headers):
        put = requests.put(
            f"{API}/admin/platform-plans/TRIAL_ORG/trial-config",
            headers=sa_headers,
            json={
                "mode": "date_range",
                "start_date": "2026-02-01T00:00:00Z",
                "end_date": "2026-03-15T00:00:00Z",
                "presets": [14, 21, 30],
            },
            timeout=15,
        )
        assert put.status_code == 200, put.text
        saved = put.json()
        assert saved["mode"] == "date_range"

        # POST init with NO trial fields → server must honor plan.trial_config dates
        r = requests.post(f"{API}/public/register/init", json={
            "portal": "ORGANIZATION",
            "plan_code": "TRIAL_ORG",
            "billing_cycle": "TRIAL",
            "company_name": f"TEST_iter30_dr_{uuid.uuid4().hex[:6]}",
            "contact_name": "Iter30 DR",
            "email": f"TEST_iter30_dr_{uuid.uuid4().hex[:8]}@example.com",
        }, timeout=15)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["is_trial"] is True
        # (2026-03-15) - (2026-02-01) = 42 days
        assert j["trial_days"] == 42, j
        assert j["trial_end"] == "2026-03-15T00:00:00Z", j


# ─────────── Trial submission without any user-picked trial fields ───────────
class TestTrialSubmitNoUserTrialFields:
    def test_default_days_pickup(self, sa_headers):
        # baseline: days=21
        requests.put(
            f"{API}/admin/platform-plans/TRIAL_ORG/trial-config",
            headers=sa_headers,
            json={"mode": "days", "days": 21, "presets": [14, 21, 30]},
            timeout=15,
        )
        r = requests.post(f"{API}/public/register/init", json={
            "portal": "ORGANIZATION",
            "plan_code": "TRIAL_ORG",
            "billing_cycle": "TRIAL",
            "company_name": f"TEST_iter30_nf_{uuid.uuid4().hex[:6]}",
            "contact_name": "NoFields",
            "email": f"TEST_iter30_nf_{uuid.uuid4().hex[:8]}@example.com",
        }, timeout=15)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["trial_days"] == 21
        assert j["status"] == "PENDING_APPROVAL"


# ─────────── Regressions ────────────
class TestRegressions:
    def test_paid_monthly_flow(self):
        init = requests.post(f"{API}/public/register/init", json={
            "portal": "ORGANIZATION",
            "plan_code": "BASIC",
            "billing_cycle": "MONTHLY",
            "company_name": f"TEST_iter30_paid_{uuid.uuid4().hex[:6]}",
            "contact_name": "Paid",
            "email": f"TEST_iter30_paid_{uuid.uuid4().hex[:8]}@example.com",
        }, timeout=15).json()
        assert init["status"] == "PENDING_PAYMENT"
        assert init["is_trial"] is False

        order = requests.post(
            f"{API}/public/register/payment/create-order",
            json={"registration_id": init["registration_id"]}, timeout=15,
        )
        assert order.status_code == 200, order.text
        assert order.json()["provider"] == "mock"

        verify = requests.post(
            f"{API}/public/register/payment/verify",
            json={"registration_id": init["registration_id"]}, timeout=15,
        )
        assert verify.status_code == 200, verify.text
        assert verify.json()["status"] == "PENDING_APPROVAL"

    def test_portal_team_strips_password_hash(self, vendor_admin_headers):
        r = requests.get(f"{API}/portal/team", headers=vendor_admin_headers, timeout=15)
        assert r.status_code == 200
        data = r.json()
        members = data if isinstance(data, list) else data.get("members", data.get("team", []))
        for m in members if isinstance(members, list) else []:
            assert "password_hash" not in m, f"password_hash leaked: {m}"

    def test_trial_dist_and_trial_vendor_still_available(self):
        r = requests.get(f"{API}/platform/public/plans", timeout=15)
        codes = {p["code"] for p in r.json()}
        assert "TRIAL_DIST" in codes
        assert "TRIAL_VENDOR" in codes
