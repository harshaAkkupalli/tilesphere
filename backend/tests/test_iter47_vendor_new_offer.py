"""
iter-47 backend tests: Vendor 'New Offer' flow.

Coverage:
- STAGE 1: POST /api/rfq as VENDOR → kind='offer', buyer_id null, vendor_tenant_id auto-stamped.
- STAGE 2: POST /api/rfq as ORG_ADMIN → 403.
- STAGE 3: GET /api/rfq as vendor returns their own offers.
- STAGE 6: Regression sanity — demo login for the 9 demo accounts + iter-44 self-heal + iter-38 sidebar.
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/") or \
           open("/app/frontend/.env").read().split("REACT_APP_BACKEND_URL=")[1].splitlines()[0].strip()

API = f"{BASE_URL}/api"


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=15)
    return r


@pytest.fixture(scope="module")
def vendor_token():
    r = _login("demo-vendor@ceranexus.com", "Demo@123")
    assert r.status_code == 200, f"vendor login failed: {r.status_code} {r.text}"
    body = r.json()
    return body.get("token"), body.get("user", {})


@pytest.fixture(scope="module")
def orgadmin_token():
    r = _login("org-admin@stonewave.example", "Demo@123")
    assert r.status_code == 200, f"orgadmin login failed: {r.status_code} {r.text}"
    return r.json().get("token")


@pytest.fixture(scope="module")
def buyer_token():
    r = _login("demo-buyer@ceranexus.com", "Demo@123")
    assert r.status_code == 200, f"buyer login failed: {r.status_code} {r.text}"
    return r.json().get("token")


# ---------------- STAGE 1 ----------------
class TestStage1_VendorCreateOffer:
    def test_vendor_can_post_offer(self, vendor_token):
        token, user = vendor_token
        payload = {
            "title": "TEST_iter47_vendor_offer",
            "tile_size": "600x600mm",
            "finish": "Glossy",
            "quantity_boxes": 50,
            "target_price": 25,
            "notes": "playwright/pytest e2e offer",
        }
        r = requests.post(
            f"{API}/rfq",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=15,
        )
        assert r.status_code == 200, f"expected 200, got {r.status_code}: {r.text}"
        data = r.json()
        assert data.get("kind") == "offer", f"expected kind='offer', got {data.get('kind')}"
        assert data.get("buyer_id") is None
        assert data.get("status") == "OPEN"
        assert data.get("vendor_tenant_id") == user.get("tenant_id"), \
            f"vendor_tenant_id should be caller tenant: got {data.get('vendor_tenant_id')} vs {user.get('tenant_id')}"
        assert data.get("title") == "TEST_iter47_vendor_offer"
        assert data.get("quantity_boxes") == 50
        assert data.get("created_by_role") in ("VENDOR_ADMIN", "VENDOR_STAFF")
        # store for STAGE 3
        pytest.iter47_offer_id = data["id"]


# ---------------- STAGE 2 ----------------
class TestStage2_OrgAdminForbidden:
    def test_orgadmin_cannot_post_rfq(self, orgadmin_token):
        r = requests.post(
            f"{API}/rfq",
            headers={"Authorization": f"Bearer {orgadmin_token}"},
            json={
                "title": "TEST_should_fail_orgadmin",
                "tile_size": "600x600mm",
                "finish": "Glossy",
                "quantity_boxes": 10,
            },
            timeout=15,
        )
        assert r.status_code == 403, f"expected 403, got {r.status_code}: {r.text}"


# ---------------- STAGE 3 ----------------
class TestStage3_VendorSeesOwnOffer:
    def test_vendor_offer_appears_in_list(self, vendor_token):
        token, _user = vendor_token
        r = requests.get(f"{API}/rfq", headers={"Authorization": f"Bearer {token}"}, timeout=15)
        assert r.status_code == 200
        items = r.json()
        assert isinstance(items, list)
        offer_id = getattr(pytest, "iter47_offer_id", None)
        assert offer_id, "STAGE 1 did not run; no offer_id"
        found = [i for i in items if i.get("id") == offer_id]
        assert found, f"created offer {offer_id} not returned in GET /api/rfq for vendor"
        row = found[0]
        assert row.get("kind") == "offer"
        assert row.get("status") == "OPEN"
        assert row.get("title") == "TEST_iter47_vendor_offer"


# ---------------- STAGE 6 (regression) ----------------
DEMO_ACCOUNTS = [
    ("admin@projexino.com", "Admin@123"),
    ("org-admin@stonewave.example", "Demo@123"),
    ("procurement@stonewave.example", "Demo@123"),
    ("sales-manager@stonewave.example", "Demo@123"),
    ("distributor@stonewave.example", "Demo@123"),
    ("warehouse@stonewave.example", "Demo@123"),
    ("dealer@morbihub.example", "Demo@123"),
    ("demo-buyer@ceranexus.com", "Demo@123"),
    ("demo-vendor@ceranexus.com", "Demo@123"),
]


@pytest.mark.parametrize("email,pw", DEMO_ACCOUNTS)
def test_regression_demo_accounts_login(email, pw):
    r = _login(email, pw)
    assert r.status_code == 200, f"{email} login failed: {r.status_code} {r.text[:200]}"
    assert r.json().get("token")


def test_regression_iter44_selfheal_login():
    """iter-44 self-heal password for orgadmin@projexino.com."""
    r = _login("orgadmin@projexino.com", "TileSphere@2BF4CF")
    assert r.status_code == 200, f"iter-44 self-heal login broken: {r.status_code} {r.text[:200]}"


def test_regression_iter38_trial_sidebar():
    """iter-38 haaharshavardhan85 login must return token."""
    r = _login("haaharshavardhan85@gmail.com", "Demo@123")
    assert r.status_code == 200, f"iter-38 trial user login broken: {r.status_code} {r.text[:200]}"


# ---------------- cleanup ----------------
def teardown_module(module):
    """Best-effort cleanup: delete any TEST_ prefixed rfq offers we created."""
    try:
        r = _login("demo-vendor@ceranexus.com", "Demo@123")
        if r.status_code != 200:
            return
        token = r.json().get("token")
        list_r = requests.get(f"{API}/rfq", headers={"Authorization": f"Bearer {token}"}, timeout=15)
        if list_r.status_code != 200:
            return
        # There is no vendor-side delete endpoint. Cleanup via mongo happens outside.
    except Exception:
        pass
