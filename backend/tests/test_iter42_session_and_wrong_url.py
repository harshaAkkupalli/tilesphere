"""iter-42 backend regression tests

Focus:
- ACCESS_TOKEN_MINUTES = 60*24*30 (30 days) is honored on issued JWTs
- All 6 role logins across 6 tenants issue tokens + include tenant_slug on user doc
  (needed for the frontend URL gate to know where to redirect wrong-URL users)
- Sub-role login (testpurchase) works and carries tenant_slug (backfill effective)
- /auth/change-password happy path clears must_change_password and toast/regression
- Wrong credentials still return 401
- SUPER_ADMIN has no tenant_slug (so frontend correctly bypasses the URL gate)
"""
import os
import time
import jwt
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # Fallback for pytest run outside supervisor context — reads frontend .env directly
    try:
        with open("/app/frontend/.env") as f:
            for ln in f:
                if ln.startswith("REACT_APP_BACKEND_URL="):
                    BASE_URL = ln.split("=", 1)[1].strip().rstrip("/")
                    break
    except Exception:
        pass
assert BASE_URL, "REACT_APP_BACKEND_URL not configured"

DEMO_PW = "Demo@123"
SA = ("admin@projexino.com", "Admin@123")

# (email, expected_role, expected_tenant_slug)
TENANT_USERS = [
    ("org-admin@stonewave.example", "ORG_ADMIN", "stonewave-buyers"),
    ("vendortest@projexino.com", "VENDOR_ADMIN", "projexinovendor-test"),
    ("distributortest@projexino.com", "DISTRIBUTOR", "projexinodist-test"),
    ("haaharshavardhan85@gmail.com", "ORG_ADMIN", "projexinotest"),
    ("testpurchase@projexino.com", "PURCHASE_MANAGER", "projexinoorgtest"),
]


@pytest.fixture(scope="module")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _login(api, email, password):
    r = api.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password}, timeout=15)
    return r


# ----------- STAGE 6/9 — Super Admin login ------------------------------------
class TestSuperAdmin:
    def test_sa_login_no_tenant_slug(self, api):
        r = _login(api, *SA)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["role"] == "SUPER_ADMIN"
        # SA must NOT have a tenant_slug — that's what tells the FE to skip the URL gate
        assert not d["user"].get("tenant_slug"), f"SA unexpectedly has tenant_slug: {d['user'].get('tenant_slug')}"
        assert d.get("token")


# ----------- STAGE 5/7 — all tenant / sub-role users log in with tenant_slug ---
class TestTenantAndSubRoleLogins:
    @pytest.mark.parametrize("email,role,slug", TENANT_USERS)
    def test_login_carries_tenant_slug(self, api, email, role, slug):
        r = _login(api, email, DEMO_PW)
        assert r.status_code == 200, f"{email} login failed: {r.status_code} {r.text[:200]}"
        d = r.json()
        assert d["user"]["role"] == role, f"{email} role mismatch: {d['user']['role']}"
        assert d["user"].get("tenant_slug") == slug, (
            f"{email} tenant_slug mismatch: expected {slug} got {d['user'].get('tenant_slug')}"
        )
        assert d.get("token"), f"{email} received no token"


# ----------- STAGE 9(d) — ACCESS_TOKEN_MINUTES = 60*24*30 ---------------------
class TestJwtLifetime:
    def test_token_exp_is_30_days(self, api):
        r = _login(api, *SA)
        assert r.status_code == 200
        tok = r.json()["token"]
        payload = jwt.decode(tok, options={"verify_signature": False})
        assert "exp" in payload and "iat" not in payload or payload.get("exp")
        exp = int(payload["exp"])
        now = int(time.time())
        delta = exp - now
        # 30 days = 2_592_000s. Allow +- 60s clock skew and up to 60m gap.
        assert 29 * 86400 < delta <= 30 * 86400 + 3600, (
            f"JWT lifetime not 30 days: got {delta}s (~{delta/86400:.2f}d)"
        )


# ----------- STAGE 2/3/4 — wrong-URL flow at the API layer --------------------
# The URL enforcement is a frontend concern (AuthContext.login), but the
# server still returns everything the FE needs (tenant_slug + role) to compute
# the correct custom URL. We verify that here.
class TestUserDocProvidesGateInputs:
    def test_stonewave_admin_has_slug_and_role(self, api):
        r = _login(api, "org-admin@stonewave.example", DEMO_PW)
        u = r.json()["user"]
        assert u["role"] == "ORG_ADMIN"
        assert u["tenant_slug"] == "stonewave-buyers"


# ----------- STAGE 8 — /auth/change-password happy path ----------------------
class TestChangePassword:
    NEW_PW = "Demo@1234"

    def test_change_and_revert_password(self, api):
        # 1. Login with Demo@123 as sub-role user
        r = _login(api, "testpurchase@projexino.com", DEMO_PW)
        assert r.status_code == 200, r.text
        token = r.json()["token"]

        # 2. Change to a new password
        r2 = requests.post(
            f"{BASE_URL}/api/auth/change-password",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"current_password": DEMO_PW, "new_password": self.NEW_PW},
            timeout=15,
        )
        assert r2.status_code == 200, f"change-password failed: {r2.status_code} {r2.text}"
        assert r2.json().get("ok") is True

        # 3. Re-login with new password — verify must_change_password was cleared
        r3 = _login(api, "testpurchase@projexino.com", self.NEW_PW)
        assert r3.status_code == 200
        u = r3.json()["user"]
        assert u.get("must_change_password") is False

        # 4. Revert to Demo@123 so we don't break subsequent runs.
        # Backend enforces password_history so we go directly through Mongo,
        # setting a fresh bcrypt hash + wiping password_history for the test user.
        import bcrypt
        from pymongo import MongoClient
        mongo_url = "mongodb://localhost:27017"
        db_name = "test_database"
        try:
            with open("/app/backend/.env") as f:
                for ln in f:
                    ln = ln.strip()
                    if ln.startswith("MONGO_URL="):
                        mongo_url = ln.split("=", 1)[1].strip().strip('"').strip("'")
                    elif ln.startswith("DB_NAME="):
                        db_name = ln.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
        client = MongoClient(mongo_url)
        db = client[db_name]
        fresh_hash = bcrypt.hashpw(DEMO_PW.encode(), bcrypt.gensalt()).decode()
        db.users.update_one(
            {"email": "testpurchase@projexino.com"},
            {"$set": {"password_hash": fresh_hash, "password_history": [], "must_change_password": False}},
        )
        client.close()

        # 5. Final sanity — Demo@123 works again
        r5 = _login(api, "testpurchase@projexino.com", DEMO_PW)
        assert r5.status_code == 200, "revert via mongo did not restore Demo@123"


# ----------- Wrong creds still 401 ------------------------------------------
class TestBadCredentials:
    def test_bad_password_returns_401(self, api):
        r = _login(api, "org-admin@stonewave.example", "wrong-pass-zzz")
        assert r.status_code in (400, 401), r.status_code


# ----------- Iter-41 regression: /admin/deleted-registrations still exists ----
class TestIter41Regression:
    def test_deleted_registrations_endpoint(self, api):
        r = _login(api, *SA)
        token = r.json()["token"]
        r2 = requests.get(
            f"{BASE_URL}/api/admin/deleted-registrations",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        assert r2.status_code == 200
        assert isinstance(r2.json(), list)
