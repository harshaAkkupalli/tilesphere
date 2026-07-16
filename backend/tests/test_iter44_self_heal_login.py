"""
iter-44 — Self-healing login test suite.

Covers:
  STAGE 1 — primary hash still works, no side effects
  STAGE 2 — hash drift + welcome-pw fallback + hash rotation
  STAGE 3 — wrong-password rejection + brute-force lockout still intact
  STAGE 4 — case-insensitive welcome-pw fallback
  STAGE 5 — sub-role user (testpurchase@projexino.com) can log in via welcome pw
  STAGE 7 — regressions: demo accounts still work; forgot-password endpoints reachable

NOTE: We DO NOT delete/modify the welcome_messages row for orgadmin@projexino.com.
After tests that mutate password_hash, we restore normal state by logging in with
the welcome-pw once (which silently rotates hash).
"""
import os
import asyncio
import pytest
import requests
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")

BASE_URL = os.environ["REACT_APP_BACKEND_URL"].rstrip("/") if os.environ.get("REACT_APP_BACKEND_URL") else None
if not BASE_URL:
    # Fallback: read from frontend/.env for pytest runs
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

ORG_ADMIN_EMAIL = "orgadmin@projexino.com"
ORG_ADMIN_WELCOME_PW = "TileSphere@2BF4CF"
SUB_ROLE_EMAIL = "testpurchase@projexino.com"


# ────────── Mongo helpers (sync-ish via anyio) ──────────
def _db():
    from pymongo import MongoClient
    return MongoClient(MONGO_URL)[DB_NAME]


def _clear_lockout(email: str):
    _db().login_attempts.delete_many({"identifier": f"email:{email.lower()}"})


def _set_random_hash(email: str):
    """Force hash drift — simulate the pain scenario."""
    import bcrypt
    random_hash = bcrypt.hashpw(b"SomethingRandom123!ThatIsNotTheWelcomePw", bcrypt.gensalt()).decode()
    _db().users.update_one({"email": email.lower()}, {"$set": {"password_hash": random_hash}})


def _get_user(email: str):
    return _db().users.find_one({"email": email.lower()})


# ────────── Fixtures ──────────
@pytest.fixture
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(autouse=True)
def _clear_locks_around_each_test():
    for e in [ORG_ADMIN_EMAIL, SUB_ROLE_EMAIL, "org-admin@stonewave.example"]:
        _clear_lockout(e)
    yield
    for e in [ORG_ADMIN_EMAIL, SUB_ROLE_EMAIL, "org-admin@stonewave.example"]:
        _clear_lockout(e)


# ══════════ STAGE 1 ══════════
class TestStage1PrimaryFlow:
    def test_demo_org_admin_login_primary_hash(self, api):
        r = api.post(f"{BASE_URL}/api/auth/login", json={
            "email": "org-admin@stonewave.example",
            "password": "Demo@123",
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert "token" in data
        assert data["user"]["role"] == "ORG_ADMIN"

    def test_no_new_welcome_message_written_on_primary_login(self, api):
        before = _db().welcome_messages.count_documents({"channel_email.to": "org-admin@stonewave.example"})
        r = api.post(f"{BASE_URL}/api/auth/login", json={
            "email": "org-admin@stonewave.example", "password": "Demo@123"
        })
        assert r.status_code == 200
        after = _db().welcome_messages.count_documents({"channel_email.to": "org-admin@stonewave.example"})
        assert after == before, "primary login must not create welcome_messages side-effects"


# ══════════ STAGE 2 ══════════
class TestStage2SelfHealFallback:
    def test_self_heal_with_historical_welcome_pw(self, api):
        # (a) drift the hash
        _set_random_hash(ORG_ADMIN_EMAIL)
        _clear_lockout(ORG_ADMIN_EMAIL)

        # (b) login with welcome pw → 200
        r = api.post(f"{BASE_URL}/api/auth/login", json={
            "email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_WELCOME_PW
        })
        assert r.status_code == 200, f"self-heal fallback failed: {r.status_code} {r.text}"
        data = r.json()
        assert data["user"]["email"] == ORG_ADMIN_EMAIL
        assert data["user"]["role"] == "ORG_ADMIN"
        assert data.get("token")

        # (c) verify DB side-effects: password_changed_at bumped, must_change cleared
        u = _get_user(ORG_ADMIN_EMAIL)
        assert u["must_change_password"] in (False, None)
        assert u.get("password_changed_at")

        # (d) subsequent login with same pw = primary hash hit — must still be 200
        r2 = api.post(f"{BASE_URL}/api/auth/login", json={
            "email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_WELCOME_PW
        })
        assert r2.status_code == 200, r2.text

    def test_welcome_message_row_preserved(self, api):
        # anchor row must survive
        row = _db().welcome_messages.find_one({
            "channel_email.to": ORG_ADMIN_EMAIL,
            "temp_password": ORG_ADMIN_WELCOME_PW,
        })
        assert row is not None, "welcome_messages anchor row for orgadmin was lost!"


# ══════════ STAGE 3 ══════════
class TestStage3WrongPasswordAndLockout:
    def test_random_password_still_rejected(self, api):
        _set_random_hash(ORG_ADMIN_EMAIL)
        _clear_lockout(ORG_ADMIN_EMAIL)
        r = api.post(f"{BASE_URL}/api/auth/login", json={
            "email": ORG_ADMIN_EMAIL, "password": "definitely-not-any-welcome-pw-XYZ"
        })
        assert r.status_code == 401
        # restore hash by welcome-pw login
        api.post(f"{BASE_URL}/api/auth/login", json={
            "email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_WELCOME_PW
        })

    def test_brute_force_lockout_kicks_in(self, api):
        target = "org-admin@stonewave.example"
        _clear_lockout(target)
        got_429 = False
        for i in range(1, 12):
            r = api.post(f"{BASE_URL}/api/auth/login", json={
                "email": target, "password": f"wrong-pw-{i}"
            })
            if r.status_code == 429:
                got_429 = True
                break
            assert r.status_code == 401, f"attempt {i} unexpected: {r.status_code}"
        assert got_429, "expected HTTP 429 after LOGIN_MAX_ATTEMPTS"
        _clear_lockout(target)


# ══════════ STAGE 4 ══════════
class TestStage4CaseTolerance:
    def test_lowercased_welcome_pw_accepted(self, api):
        _set_random_hash(ORG_ADMIN_EMAIL)
        _clear_lockout(ORG_ADMIN_EMAIL)
        lower = ORG_ADMIN_WELCOME_PW.lower()
        assert lower != ORG_ADMIN_WELCOME_PW  # sanity - original had upper
        r = api.post(f"{BASE_URL}/api/auth/login", json={
            "email": ORG_ADMIN_EMAIL, "password": lower
        })
        assert r.status_code == 200, f"case-insensitive fallback failed: {r.status_code} {r.text}"
        assert r.json()["user"]["email"] == ORG_ADMIN_EMAIL
        # restore canonical hash
        api.post(f"{BASE_URL}/api/auth/login", json={
            "email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_WELCOME_PW
        })


# ══════════ STAGE 5 ══════════
class TestStage5SubRoleUser:
    def test_sub_role_welcome_pw_login(self, api):
        # locate welcome pw for testpurchase
        wm = _db().welcome_messages.find_one({
            "channel_email.to": SUB_ROLE_EMAIL,
            "temp_password": {"$nin": [None, ""]},
        })
        if not wm:
            pytest.skip("no welcome_messages row for testpurchase; skip self-heal path (STAGE 5b)")
        temp_pw = wm["temp_password"]

        _set_random_hash(SUB_ROLE_EMAIL)
        _clear_lockout(SUB_ROLE_EMAIL)
        r = api.post(f"{BASE_URL}/api/auth/login", json={
            "email": SUB_ROLE_EMAIL, "password": temp_pw
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["user"]["role"] == "PURCHASE_MANAGER"
        assert data["user"].get("tenant_slug") == "projexinoorgtest" or (data.get("tenant") or {}).get("slug") == "projexinoorgtest"

    def test_sub_role_tenant_slug_backfilled(self, api):
        u = _get_user(SUB_ROLE_EMAIL)
        assert u is not None
        assert u.get("tenant_slug") == "projexinoorgtest"


# ══════════ STAGE 7 (regression smoke) ══════════
class TestStage7Regression:
    @pytest.mark.parametrize("email", [
        "admin@projexino.com",
        "org-admin@stonewave.example",
        "procurement@stonewave.example",
        "sales-manager@stonewave.example",
        "distributor@stonewave.example",
        "warehouse@stonewave.example",
        "dealer@morbihub.example",
        "demo-vendor@ceranexus.com",
        "demo-buyer@ceranexus.com",
    ])
    def test_demo_accounts_still_work(self, api, email):
        pw = "Admin@123" if email == "admin@projexino.com" else "Demo@123"
        r = api.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": pw})
        assert r.status_code == 200, f"{email} login broken: {r.status_code} {r.text[:200]}"
        assert r.json().get("token")

    def test_forgot_password_endpoint_reachable(self, api):
        # Fresh account request/reset flow — just ensure endpoint responds sensibly
        r = api.post(f"{BASE_URL}/api/auth/forgot-password", json={"email": "org-admin@stonewave.example"})
        # accept 200 or 202 — must NOT be 404/500
        assert r.status_code in (200, 202), f"forgot-password broke: {r.status_code} {r.text[:200]}"
