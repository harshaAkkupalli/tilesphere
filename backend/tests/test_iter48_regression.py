"""iter-48 STAGE E regression sanity tests.
Verifies iter-47 stages that must still work after RFQ.jsx tenant_id field-name fix:
(a) POST /api/rfq as demo-vendor creates kind='offer'
(c) 9 demo accounts login via /login (iter-45 bypass)
(d) iter-44 self-healing login: orgadmin@projexino.com / TileSphere@2BF4CF
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/") or \
           open("/app/frontend/.env").read().split("REACT_APP_BACKEND_URL=")[1].split("\n")[0].strip()


def login(email, password):
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      headers={"Content-Type": "application/json"},
                      json={"email": email, "password": password}, timeout=15)
    return r


# ========== STAGE E(a): vendor POST /api/rfq → kind='offer' ==========
class TestVendorOfferCreation:
    def test_vendor_can_create_offer(self):
        r = login("demo-vendor@ceranexus.com", "Demo@123")
        assert r.status_code == 200, f"vendor login failed: {r.text}"
        token = r.json().get("token")
        assert token
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = {
            "title": "TEST_iter48_regression_offer",
            "tile_size": "600x600mm",
            "finish": "Glossy",
            "quantity_boxes": 50,
            "target_price": 850,
            "notes": "regression sanity",
        }
        cr = requests.post(f"{BASE_URL}/api/rfq", json=payload, headers=headers, timeout=15)
        assert cr.status_code in (200, 201), f"create failed: {cr.status_code} {cr.text}"
        created = cr.json()
        assert created.get("kind") == "offer", f"expected kind=offer, got {created.get('kind')!r}"
        assert created.get("title") == "TEST_iter48_regression_offer"

        # Verify GET returns it
        gr = requests.get(f"{BASE_URL}/api/rfq", headers=headers, timeout=15)
        assert gr.status_code == 200
        assert any(r["id"] == created["id"] for r in gr.json())

        # Cleanup
        rid = created["id"]
        # Try delete endpoint (best-effort)
        try:
            requests.delete(f"{BASE_URL}/api/rfq/{rid}", headers=headers, timeout=10)
        except Exception:
            pass


# ========== STAGE E(c): 9 demo accounts login ==========
DEMO_ACCOUNTS = [
    ("admin@projexino.com", "Admin@123"),
    ("org-admin@stonewave.example", "Demo@123"),
    ("procurement@stonewave.example", "Demo@123"),
    ("sales-manager@stonewave.example", "Demo@123"),
    ("sales-exec1@stonewave.example", "Demo@123"),
    ("distributor@stonewave.example", "Demo@123"),
    ("warehouse@stonewave.example", "Demo@123"),
    ("dealer@morbihub.example", "Demo@123"),
    ("demo-vendor@ceranexus.com", "Demo@123"),
]


@pytest.mark.parametrize("email,password", DEMO_ACCOUNTS)
def test_demo_account_login(email, password):
    r = login(email, password)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text[:200]}"
    body = r.json()
    assert body.get("token"), f"no token for {email}"


# ========== STAGE E(d): iter-44 self-heal login ==========
def test_iter44_selfheal_login():
    r = login("orgadmin@projexino.com", "TileSphere@2BF4CF")
    assert r.status_code == 200, f"iter-44 self-heal login failed: {r.status_code} {r.text[:200]}"
    assert r.json().get("token")
