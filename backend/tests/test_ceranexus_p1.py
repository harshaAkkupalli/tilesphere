"""
CeraNexus P1 feature tests:
- Seeded demo accounts (vendor/buyer/admin)
- Public tenant resolution by slug (white-label themed login)
- Vendor staff invite + listing
- Brute-force lockout (5 fails -> 15 min)
- Logo upload via Emergent Object Storage
- File serving via /api/files/{path}
- Smoke test for previously passing endpoints
- Multi-tenant isolation
"""
import io
import os
import uuid
import struct
import zlib
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

ADMIN_EMAIL = "admin@projexino.com"
ADMIN_PASSWORD = "Admin@123"
VENDOR_EMAIL = "demo-vendor@ceranexus.com"
VENDOR_PASSWORD = "Demo@123"
BUYER_EMAIL = "demo-buyer@ceranexus.com"
BUYER_PASSWORD = "Demo@123"

state = {}


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _bearer_json(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _login(email: str, password: str):
    return requests.post(f"{API}/auth/login", json={"email": email, "password": password})


def _make_png_bytes(size_px: int = 1) -> bytes:
    """Construct a minimal valid PNG file."""
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", size_px, size_px, 8, 2, 0, 0, 0)
    # raw scanline: filter byte + RGB pixels
    raw = b""
    for _ in range(size_px):
        raw += b"\x00" + b"\xff\x00\x00" * size_px
    idat = zlib.compress(raw)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


# =========================================================================
# Seed accounts
# =========================================================================
class TestSeededAccounts:
    def test_admin_login(self):
        r = _login(ADMIN_EMAIL, ADMIN_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["role"] == "SUPER_ADMIN"
        state["admin_token"] = d["token"]

    def test_vendor_login(self):
        r = _login(VENDOR_EMAIL, VENDOR_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["email"] == VENDOR_EMAIL
        assert d["user"]["role"] == "VENDOR_ADMIN"
        assert d["user"]["account_status"] == "APPROVED"
        assert d["tenant"] is not None
        assert d["tenant"]["name"] == "Claymont Ceramics"
        assert d["tenant"]["slug"] == "claymont-ceramics"
        assert d["tenant"]["status"] == "APPROVED"
        state["vendor_token"] = d["token"]
        state["vendor_tenant_id"] = d["tenant"]["id"]
        state["vendor_user_id"] = d["user"]["id"]

    def test_buyer_login(self):
        r = _login(BUYER_EMAIL, BUYER_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["role"] == "BUYER"
        assert d["user"]["account_status"] == "APPROVED"
        state["buyer_token"] = d["token"]
        state["buyer_user_id"] = d["user"]["id"]

    def test_vendor_catalog_seeded(self):
        token = state["vendor_token"]
        r = requests.get(f"{API}/vendor/catalog", headers=_bearer(token))
        assert r.status_code == 200, r.text
        items = r.json()
        assert isinstance(items, list)
        assert len(items) >= 4, f"Expected >=4 seeded items, got {len(items)}"
        names = {i["name"] for i in items}
        # Must contain at least one known seeded name
        assert any(n in names for n in {"Terracotta Heritage", "Lappato Sand 60x120",
                                       "Glossy Ivory 80x80", "Matte Stoneware"})


# =========================================================================
# Public tenant resolution
# =========================================================================
class TestPublicTenantResolution:
    def test_public_tenant_ok(self):
        r = requests.get(f"{API}/public/tenants/claymont-ceramics")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["slug"] == "claymont-ceramics"
        assert d["name"] == "Claymont Ceramics"
        assert d["status"] == "APPROVED"
        b = d["branding"]
        assert b["company_name"] == "Claymont Ceramics"
        assert b["primary_color"]
        assert b["secondary_color"]

    def test_public_tenant_not_found(self):
        r = requests.get(f"{API}/public/tenants/does-not-exist-xyz")
        assert r.status_code == 404

    def test_public_tenant_no_sensitive_fields(self):
        r = requests.get(f"{API}/public/tenants/claymont-ceramics")
        assert r.status_code == 200
        d = r.json()
        # Sensitive fields must NOT be exposed at top level
        for forbidden in ("tax_id", "address", "contact_phone", "contact_email"):
            assert forbidden not in d, f"Field '{forbidden}' should not be public"
        # Nor nested in branding
        for forbidden in ("tax_id", "address", "contact_phone", "contact_email"):
            assert forbidden not in d["branding"], f"Field '{forbidden}' should not be in branding"


# =========================================================================
# Vendor staff invite
# =========================================================================
class TestVendorStaffInvite:
    def test_invite_staff_as_vendor_admin(self):
        token = state["vendor_token"]
        # Backend lowercases emails on save; use lowercase to match returned value
        email = f"test_staff_{uuid.uuid4().hex[:8]}@ceranexus.com"
        body = {"email": email, "full_name": "Test Staff", "password": "Staff@123"}
        r = requests.post(f"{API}/vendor/staff", json=body, headers=_bearer_json(token))
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["email"] == email
        assert d["role"] == "VENDOR_STAFF"
        assert d["account_status"] == "PENDING_APPROVAL"
        assert d["tenant_id"] == state["vendor_tenant_id"]
        state["staff_email"] = email
        state["staff_password"] = "Staff@123"
        state["staff_id"] = d["id"]

    def test_list_staff_as_vendor_admin(self):
        token = state["vendor_token"]
        r = requests.get(f"{API}/vendor/staff", headers=_bearer(token))
        assert r.status_code == 200, r.text
        users = r.json()
        emails = [u["email"] for u in users]
        assert state["staff_email"] in emails
        # all entries must belong to the same tenant
        for u in users:
            assert u["tenant_id"] == state["vendor_tenant_id"]

    def test_vendor_staff_cannot_invite(self):
        # Approve the new staff first via admin so they can login
        admin_token = state["admin_token"]
        rr = requests.post(
            f"{API}/admin/users/{state['staff_id']}/action",
            json={"action": "APPROVE"},
            headers=_bearer_json(admin_token),
        )
        assert rr.status_code == 200

        login = _login(state["staff_email"], state["staff_password"])
        assert login.status_code == 200, login.text
        staff_token = login.json()["token"]

        # VENDOR_STAFF tries to invite another staff -> must be 403
        r = requests.post(
            f"{API}/vendor/staff",
            json={"email": f"TEST_otherstaff_{uuid.uuid4().hex[:6]}@x.com",
                  "full_name": "X", "password": "Pass@123"},
            headers=_bearer_json(staff_token),
        )
        assert r.status_code == 403, r.text

        # VENDOR_STAFF tries to list staff -> must be 403
        r2 = requests.get(f"{API}/vendor/staff", headers=_bearer(staff_token))
        assert r2.status_code == 403


# =========================================================================
# Brute-force lockout
# =========================================================================
@pytest.fixture(scope="class")
def cleanup_login_attempts():
    """Clean up login_attempts after brute-force tests to avoid locking real demo accounts."""
    yield
    try:
        # Best-effort: succeed-login any locked demo account to clear it; if locked, sleep is not feasible.
        # As a safety net, we also nuke via direct mongo (only works inside test container).
        import asyncio
        from motor.motor_asyncio import AsyncIOMotorClient
        async def _clean():
            c = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
            db = c[os.environ.get("DB_NAME", "test_database")]
            await db.login_attempts.delete_many({})
        asyncio.get_event_loop().run_until_complete(_clean())
    except Exception:
        pass


@pytest.mark.usefixtures("cleanup_login_attempts")
class TestBruteForceLockout:
    def test_lockout_after_5_failed_attempts(self):
        # Throwaway email to avoid impacting other tests using same identifier
        bogus = f"TEST_bf_{uuid.uuid4().hex[:8]}@ceranexus.com"
        # 5 failed attempts -> 401 each
        for i in range(5):
            r = requests.post(f"{API}/auth/login", json={"email": bogus, "password": "wrong"})
            assert r.status_code == 401, f"Attempt {i+1}: expected 401 got {r.status_code} {r.text}"
        # 6th attempt -> 429 with "Too many failed attempts" detail
        r6 = requests.post(f"{API}/auth/login", json={"email": bogus, "password": "wrong"})
        assert r6.status_code == 429, r6.text
        assert "Too many failed attempts" in r6.json().get("detail", "")

    def test_successful_login_resets_counter(self):
        # Use a real demo account; intentionally fail 3 times then succeed
        # Then make 5 more wrong attempts and confirm we hit lockout (counter was reset)
        # Note: identifier is per-IP+email; only this email is impacted.
        # First make 3 wrong attempts
        for _ in range(3):
            r = requests.post(f"{API}/auth/login", json={"email": BUYER_EMAIL, "password": "wrong"})
            assert r.status_code == 401
        # Now succeed -> counter should be cleared
        r_ok = _login(BUYER_EMAIL, BUYER_PASSWORD)
        assert r_ok.status_code == 200, r_ok.text
        # Verify we can still fail without immediate lock by doing 4 more wrong attempts
        for i in range(4):
            r = requests.post(f"{API}/auth/login", json={"email": BUYER_EMAIL, "password": "wrong"})
            assert r.status_code == 401, f"Attempt {i+1}: expected 401, counter likely not reset"
        # Now succeed again to clear before suite ends (prevent locking real account)
        r_ok2 = _login(BUYER_EMAIL, BUYER_PASSWORD)
        assert r_ok2.status_code == 200, "Could not reset buyer lockout - subsequent tests may fail"


# =========================================================================
# Logo upload (Emergent object storage)
# =========================================================================
class TestLogoUpload:
    def test_upload_valid_png(self):
        token = state["vendor_token"]
        png = _make_png_bytes(1)
        files = {"file": ("logo.png", io.BytesIO(png), "image/png")}
        r = requests.post(f"{API}/vendor/upload-logo", files=files, headers=_bearer(token))
        assert r.status_code == 200, r.text
        d = r.json()
        assert "path" in d and "url" in d
        assert d["url"].startswith("/api/files/")
        state["upload_path"] = d["path"]
        state["upload_url"] = d["url"]

        # tenant branding.logo_url should be updated
        me = requests.get(f"{API}/auth/me", headers=_bearer(token))
        assert me.status_code == 200
        tenant = me.json()["tenant"]
        assert tenant["branding"]["logo_url"] == d["url"]

    def test_upload_rejects_oversized_file(self):
        token = state["vendor_token"]
        big = b"\x89PNG\r\n\x1a\n" + b"x" * (2 * 1024 * 1024 + 100)
        files = {"file": ("big.png", io.BytesIO(big), "image/png")}
        r = requests.post(f"{API}/vendor/upload-logo", files=files, headers=_bearer(token))
        assert r.status_code == 400, r.text
        assert "too large" in r.json().get("detail", "").lower()

    def test_upload_rejects_non_image(self):
        token = state["vendor_token"]
        files = {"file": ("bad.txt", io.BytesIO(b"hello"), "text/plain")}
        r = requests.post(f"{API}/vendor/upload-logo", files=files, headers=_bearer(token))
        assert r.status_code == 400, r.text
        assert "unsupported" in r.json().get("detail", "").lower()

    def test_serve_uploaded_file(self):
        path = state.get("upload_path")
        assert path, "Upload path missing; previous upload may have failed"
        r = requests.get(f"{BASE_URL}/api/files/{path}")
        assert r.status_code == 200, r.text
        ct = r.headers.get("Content-Type", "")
        assert ct.startswith("image/"), f"Expected image content-type, got {ct}"
        assert len(r.content) > 0


# =========================================================================
# Smoke test previously-passing endpoints
# =========================================================================
class TestSmokeExistingFlows:
    def test_auth_me_admin(self):
        r = requests.get(f"{API}/auth/me", headers=_bearer(state["admin_token"]))
        assert r.status_code == 200
        assert r.json()["user"]["role"] == "SUPER_ADMIN"

    def test_admin_tenants(self):
        r = requests.get(f"{API}/admin/tenants", headers=_bearer(state["admin_token"]))
        assert r.status_code == 200
        tenants = r.json()
        assert any(t["slug"] == "claymont-ceramics" for t in tenants)

    def test_vendor_catalog_crud(self):
        token = state["vendor_token"]
        # Create
        payload = {
            "name": f"TEST_Tile_{uuid.uuid4().hex[:6]}",
            "tile_size": "300x300mm", "finish": "Matte",
            "batch_number": "T-001", "shade_code": "X-1", "grade": "Standard",
            "boxes_available": 10, "pallets_available": 1, "price_per_box": 100.0,
        }
        r = requests.post(f"{API}/vendor/catalog", json=payload, headers=_bearer_json(token))
        assert r.status_code == 200, r.text
        item_id = r.json()["id"]
        # Update
        payload2 = {**payload, "price_per_box": 150.0}
        ru = requests.patch(f"{API}/vendor/catalog/{item_id}", json=payload2, headers=_bearer_json(token))
        assert ru.status_code == 200
        assert ru.json()["price_per_box"] == 150.0
        # Delete
        rd = requests.delete(f"{API}/vendor/catalog/{item_id}", headers=_bearer(token))
        assert rd.status_code == 200

    def test_full_rfq_bid_award_milestone(self):
        buyer = state["buyer_token"]
        vendor = state["vendor_token"]
        tenant_id = state["vendor_tenant_id"]

        # Buyer creates RFQ targeted at vendor
        rfq_body = {
            "title": "TEST RFQ", "tile_size": "600x600mm", "finish": "Matte",
            "quantity_boxes": 50, "target_price": 1000, "vendor_tenant_id": tenant_id,
        }
        r = requests.post(f"{API}/rfq", json=rfq_body, headers=_bearer_json(buyer))
        assert r.status_code == 200, r.text
        rfq_id = r.json()["id"]

        # Vendor bids
        rb = requests.post(f"{API}/rfq/{rfq_id}/bid",
                           json={"price_per_box": 950, "delivery_days": 14},
                           headers=_bearer_json(vendor))
        assert rb.status_code == 200, rb.text
        bid_id = rb.json()["id"]

        # Buyer awards
        ra = requests.post(f"{API}/rfq/{rfq_id}/award/{bid_id}", headers=_bearer_json(buyer))
        assert ra.status_code == 200, ra.text
        order_id = ra.json()["order"]["id"]

        # Vendor updates milestone
        rm = requests.post(f"{API}/orders/{order_id}/milestone",
                           json={"stage": "KILN_FIRING", "note": "Firing started"},
                           headers=_bearer_json(vendor))
        assert rm.status_code == 200, rm.text
        assert rm.json()["current_stage"] == "KILN_FIRING"


# =========================================================================
# Multi-tenant isolation
# =========================================================================
class TestTenantIsolation:
    def test_new_vendor_cannot_see_demo_vendor_data(self):
        # Register a new vendor tenant
        email = f"TEST_v2_{uuid.uuid4().hex[:8]}@ceranexus.com".lower()
        body = {
            "email": email, "password": "Pass@1234", "full_name": "Other Vendor",
            "role": "VENDOR_ADMIN", "organization_name": f"OtherCo_{uuid.uuid4().hex[:6]}",
        }
        r = requests.post(f"{API}/auth/register", json=body)
        assert r.status_code == 200, r.text
        new_user_id = r.json()["user"]["id"]
        new_tenant_id = r.json()["tenant"]["id"]

        # Approve tenant and user via admin
        admin = state["admin_token"]
        ra = requests.post(f"{API}/admin/tenants/{new_tenant_id}/action",
                           json={"action": "APPROVE"}, headers=_bearer_json(admin))
        assert ra.status_code == 200
        # User cascade should APPROVE them too, but ensure
        requests.post(f"{API}/admin/users/{new_user_id}/action",
                      json={"action": "APPROVE"}, headers=_bearer_json(admin))

        # Login as new vendor
        lr = _login(email, "Pass@1234")
        assert lr.status_code == 200, lr.text
        other_token = lr.json()["token"]

        # Other vendor's catalog must be empty (not see Claymont's items)
        rc = requests.get(f"{API}/vendor/catalog", headers=_bearer(other_token))
        assert rc.status_code == 200
        assert rc.json() == []

        # Other vendor's staff list should only contain themselves
        rs = requests.get(f"{API}/vendor/staff", headers=_bearer(other_token))
        assert rs.status_code == 200
        for u in rs.json():
            assert u["tenant_id"] == new_tenant_id
        # The demo staff email should NOT appear
        emails = [u["email"] for u in rs.json()]
        assert state["staff_email"] not in emails
        assert VENDOR_EMAIL not in emails
