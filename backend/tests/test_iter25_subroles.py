"""
iter-25 backend tests:
 - Verify all 11 new sub-role demo logins return 200 + token + expected role.
 - Verify regression: org-admin and ca login still work.
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
LOGIN = f"{BASE_URL}/api/auth/login"

# (email, expected_role)
SUB_ROLE_USERS = [
    ("finance@stonewave.example",       "FINANCE_MANAGER"),
    ("inventory@stonewave.example",     "INVENTORY_MANAGER"),
    ("production@stonewave.example",    "PRODUCTION_MANAGER"),
    ("sales@stonewave.example",         "SALES_MARKETING_MANAGER"),
    ("qc@stonewave.example",            "QC_MANAGER"),
    ("dispatch@stonewave.example",      "DISPATCH_MANAGER"),
    ("store@stonewave.example",         "STORE_MANAGER"),
    ("hr@stonewave.example",            "HR_MANAGER"),
    ("purchase-exec@stonewave.example", "PURCHASE_EXECUTIVE"),
    ("dispatch-exec@stonewave.example", "DISPATCH_EXECUTIVE"),
    ("accounts-exec@stonewave.example", "ACCOUNTS_EXECUTIVE"),
]

REGRESSION_USERS = [
    ("org-admin@stonewave.example", "ORG_ADMIN"),
    ("ca@stonewave.example",        "CA"),
]


@pytest.fixture(scope="module")
def session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.mark.parametrize("email,expected_role", SUB_ROLE_USERS)
def test_subrole_login(session, email, expected_role):
    r = session.post(LOGIN, json={"email": email, "password": "Demo@123"}, timeout=20)
    assert r.status_code == 200, f"{email} login failed: {r.status_code} {r.text[:300]}"
    data = r.json()
    assert "token" in data and isinstance(data["token"], str) and len(data["token"]) > 20, \
        f"{email} missing/invalid token"
    assert "user" in data, f"{email} response missing user"
    assert data["user"].get("role") == expected_role, \
        f"{email} role={data['user'].get('role')} expected={expected_role}"
    # user object should not leak _id
    assert "_id" not in data["user"], f"{email} user leaks mongodb _id"


@pytest.mark.parametrize("email,expected_role", REGRESSION_USERS)
def test_regression_login(session, email, expected_role):
    r = session.post(LOGIN, json={"email": email, "password": "Demo@123"}, timeout=20)
    assert r.status_code == 200, f"{email} login failed: {r.status_code} {r.text[:300]}"
    data = r.json()
    assert data["user"].get("role") == expected_role


def test_wrong_password_rejected(session):
    r = session.post(LOGIN, json={"email": "finance@stonewave.example", "password": "WrongPass"}, timeout=20)
    assert r.status_code in (400, 401, 403), f"Expected auth failure, got {r.status_code}"


def test_me_endpoint_after_login(session):
    r = session.post(LOGIN, json={"email": "hr@stonewave.example", "password": "Demo@123"}, timeout=20)
    assert r.status_code == 200
    token = r.json()["token"]
    me = session.get(f"{BASE_URL}/api/auth/me", headers={"Authorization": f"Bearer {token}"}, timeout=20)
    assert me.status_code == 200, f"/auth/me failed: {me.status_code} {me.text[:200]}"
    body = me.json()
    # Body may or may not wrap; accept either shape
    role = body.get("role") or (body.get("user") or {}).get("role")
    assert role == "HR_MANAGER", f"me role mismatch: {body}"
