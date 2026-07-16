"""
CeraNexus backend end-to-end test suite.
Covers: auth + PENDING_APPROVAL gating, super-admin approval cascade,
vendor catalog + branding, multi-tenant isolation, RFQ→bid→award→order
→milestone flow, and authorization boundaries.

All tests use the external REACT_APP_BACKEND_URL with /api prefix.
"""
import os
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

ADMIN_EMAIL = "admin@projexino.com"
ADMIN_PASSWORD = "Admin@123"

# Unique suffix per test session
SUFFIX = uuid.uuid4().hex[:8]


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


# --------- Shared state captured across ordered tests ---------
state = {}


# =========================================================================
# Health & Admin login
# =========================================================================
class TestHealthAndAdminAuth:
    def test_root(self):
        r = requests.get(f"{API}/")
        assert r.status_code == 200
        data = r.json()
        assert data["service"] == "CeraNexus"
        assert data["status"] == "ok"

    def test_admin_login(self):
        r = requests.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
        assert r.status_code == 200, r.text
        data = r.json()
        assert "token" in data
        assert data["user"]["email"] == ADMIN_EMAIL
        assert data["user"]["role"] == "SUPER_ADMIN"
        assert data["user"]["account_status"] == "APPROVED"
        # password_hash must not leak
        assert "password_hash" not in data["user"]
        # cookie should be set
        assert "access_token" in r.cookies
        state["admin_token"] = data["token"]

    def test_admin_login_wrong_password(self):
        r = requests.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": "wrong"})
        assert r.status_code == 401

    def test_admin_me(self):
        r = requests.get(f"{API}/auth/me", headers=_bearer(state["admin_token"]))
        assert r.status_code == 200
        assert r.json()["user"]["role"] == "SUPER_ADMIN"

    def test_me_unauthenticated(self):
        r = requests.get(f"{API}/auth/me")
        assert r.status_code == 401


# =========================================================================
# Vendor registration + PENDING_APPROVAL gating
# =========================================================================
class TestVendorRegistrationAndGating:
    def test_vendor_register(self):
        email = f"TEST_vendor1_{SUFFIX}@example.com"
        r = requests.post(f"{API}/auth/register", json={
            "email": email,
            "password": "Test@123",
            "full_name": "Vendor One",
            "role": "VENDOR_ADMIN",
            "organization_name": f"Acme Ceramics {SUFFIX}",
            "slug": f"acme-{SUFFIX}",
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["user"]["account_status"] == "PENDING_APPROVAL"
        assert data["user"]["role"] == "VENDOR_ADMIN"
        assert data["tenant"]["status"] == "PENDING_APPROVAL"
        assert data["tenant"]["name"] == f"Acme Ceramics {SUFFIX}"
        assert "token" in data
        state["v1_email"] = email
        state["v1_token"] = data["token"]
        state["v1_user_id"] = data["user"]["id"]
        state["v1_tenant_id"] = data["tenant"]["id"]

    def test_vendor_register_missing_org_fails(self):
        r = requests.post(f"{API}/auth/register", json={
            "email": f"TEST_noorg_{SUFFIX}@example.com",
            "password": "Test@123",
            "full_name": "No Org",
            "role": "VENDOR_ADMIN",
        })
        assert r.status_code == 400

    def test_vendor_register_duplicate_email(self):
        r = requests.post(f"{API}/auth/register", json={
            "email": state["v1_email"],
            "password": "Test@123",
            "full_name": "Dup",
            "role": "VENDOR_ADMIN",
            "organization_name": "Dup Org",
        })
        assert r.status_code == 400

    def test_pending_vendor_blocked_from_profile(self):
        r = requests.get(f"{API}/vendor/profile", headers=_bearer(state["v1_token"]))
        assert r.status_code == 403
        assert "Pending Super Admin Approval" in r.json()["detail"]

    def test_pending_vendor_blocked_from_catalog(self):
        r = requests.get(f"{API}/vendor/catalog", headers=_bearer(state["v1_token"]))
        assert r.status_code == 403

    def test_pending_vendor_blocked_from_admin(self):
        r = requests.get(f"{API}/admin/tenants", headers=_bearer(state["v1_token"]))
        assert r.status_code == 403


# =========================================================================
# Super Admin approval flow
# =========================================================================
class TestSuperAdminApproval:
    def test_list_pending_tenants(self):
        r = requests.get(f"{API}/admin/tenants?status_filter=PENDING_APPROVAL",
                         headers=_bearer(state["admin_token"]))
        assert r.status_code == 200
        tenants = r.json()
        ids = [t["id"] for t in tenants]
        assert state["v1_tenant_id"] in ids

    def test_admin_stats(self):
        r = requests.get(f"{API}/admin/stats", headers=_bearer(state["admin_token"]))
        assert r.status_code == 200
        d = r.json()
        assert d["pending_tenants"] >= 1
        assert d["total_users"] >= 2

    def test_approve_vendor_tenant_cascades(self):
        r = requests.post(
            f"{API}/admin/tenants/{state['v1_tenant_id']}/action",
            headers=_bearer(state["admin_token"]),
            json={"action": "APPROVE"},
        )
        assert r.status_code == 200
        assert r.json()["new_status"] == "APPROVED"

        # Verify cascade: vendor user can now access profile
        r2 = requests.get(f"{API}/vendor/profile", headers=_bearer(state["v1_token"]))
        assert r2.status_code == 200, r2.text
        profile = r2.json()
        assert profile["status"] == "APPROVED"
        assert profile["id"] == state["v1_tenant_id"]

        # Verify /auth/me reflects new status
        me = requests.get(f"{API}/auth/me", headers=_bearer(state["v1_token"])).json()
        assert me["user"]["account_status"] == "APPROVED"

    def test_non_admin_cannot_call_admin_endpoints(self):
        r = requests.get(f"{API}/admin/tenants", headers=_bearer(state["v1_token"]))
        assert r.status_code == 403
        r2 = requests.get(f"{API}/admin/stats", headers=_bearer(state["v1_token"]))
        assert r2.status_code == 403
        r3 = requests.post(f"{API}/admin/tenants/{state['v1_tenant_id']}/action",
                           headers=_bearer(state["v1_token"]), json={"action": "SUSPEND"})
        assert r3.status_code == 403


# =========================================================================
# Vendor branding & catalog CRUD
# =========================================================================
class TestVendorCatalogAndBranding:
    def test_update_branding(self):
        r = requests.patch(f"{API}/vendor/profile",
                           headers=_bearer(state["v1_token"]),
                           json={
                               "logo_url": "https://example.com/logo.png",
                               "primary_color": "#FF5733",
                               "secondary_color": "#000000",
                               "address": "123 Tile St",
                               "tax_id": "TAX-001",
                           })
        assert r.status_code == 200, r.text
        t = r.json()
        assert t["branding"]["logo_url"] == "https://example.com/logo.png"
        assert t["branding"]["primary_color"] == "#FF5733"
        assert t["address"] == "123 Tile St"
        assert t["tax_id"] == "TAX-001"

        # Verify persistence via GET
        r2 = requests.get(f"{API}/vendor/profile", headers=_bearer(state["v1_token"]))
        assert r2.json()["branding"]["primary_color"] == "#FF5733"

    def test_create_catalog_item(self):
        payload = {
            "name": "Glossy Ivory Tile",
            "tile_size": "600x600mm",
            "finish": "Glossy",
            "batch_number": "B-2026-001",
            "shade_code": "IVR-12",
            "grade": "Premium",
            "boxes_available": 500,
            "pallets_available": 20,
            "price_per_box": 24.5,
            "description": "Premium glossy ivory ceramic tile",
        }
        r = requests.post(f"{API}/vendor/catalog",
                          headers=_bearer(state["v1_token"]),
                          json=payload)
        assert r.status_code == 200, r.text
        item = r.json()
        assert item["name"] == payload["name"]
        assert item["batch_number"] == "B-2026-001"
        assert item["shade_code"] == "IVR-12"
        assert item["boxes_available"] == 500
        assert "id" in item
        state["v1_item_id"] = item["id"]

        # GET to verify persistence
        r2 = requests.get(f"{API}/vendor/catalog", headers=_bearer(state["v1_token"]))
        assert r2.status_code == 200
        ids = [i["id"] for i in r2.json()]
        assert state["v1_item_id"] in ids

    def test_update_catalog_item(self):
        payload = {
            "name": "Glossy Ivory Tile v2",
            "tile_size": "600x600mm",
            "finish": "Glossy",
            "batch_number": "B-2026-001",
            "shade_code": "IVR-12",
            "grade": "Premium",
            "boxes_available": 600,
            "pallets_available": 24,
            "price_per_box": 25.0,
        }
        r = requests.patch(f"{API}/vendor/catalog/{state['v1_item_id']}",
                           headers=_bearer(state["v1_token"]), json=payload)
        assert r.status_code == 200
        assert r.json()["boxes_available"] == 600
        assert r.json()["name"] == "Glossy Ivory Tile v2"


# =========================================================================
# Multi-tenant isolation
# =========================================================================
class TestMultiTenantIsolation:
    def test_register_and_approve_second_vendor(self):
        email = f"TEST_vendor2_{SUFFIX}@example.com"
        r = requests.post(f"{API}/auth/register", json={
            "email": email,
            "password": "Test@123",
            "full_name": "Vendor Two",
            "role": "VENDOR_ADMIN",
            "organization_name": f"Bravo Tiles {SUFFIX}",
            "slug": f"bravo-{SUFFIX}",
        })
        assert r.status_code == 200, r.text
        data = r.json()
        state["v2_token"] = data["token"]
        state["v2_tenant_id"] = data["tenant"]["id"]

        # Approve via admin
        ap = requests.post(
            f"{API}/admin/tenants/{state['v2_tenant_id']}/action",
            headers=_bearer(state["admin_token"]),
            json={"action": "APPROVE"},
        )
        assert ap.status_code == 200

    def test_vendor2_catalog_isolated(self):
        # vendor 2 sees nothing initially
        r = requests.get(f"{API}/vendor/catalog", headers=_bearer(state["v2_token"]))
        assert r.status_code == 200
        ids = [i["id"] for i in r.json()]
        assert state["v1_item_id"] not in ids, "Multi-tenant leak: vendor2 sees vendor1's items"

        # vendor 2 creates own item
        r2 = requests.post(f"{API}/vendor/catalog", headers=_bearer(state["v2_token"]), json={
            "name": "Matte Slate",
            "tile_size": "300x600mm",
            "finish": "Matte",
            "batch_number": "B2-001",
            "shade_code": "SLT-08",
            "grade": "Standard",
            "boxes_available": 100,
            "pallets_available": 5,
            "price_per_box": 18.0,
        })
        assert r2.status_code == 200
        state["v2_item_id"] = r2.json()["id"]

        # vendor 1 still only sees its own
        r3 = requests.get(f"{API}/vendor/catalog", headers=_bearer(state["v1_token"]))
        v1_ids = [i["id"] for i in r3.json()]
        assert state["v2_item_id"] not in v1_ids
        assert state["v1_item_id"] in v1_ids

    def test_vendor2_cannot_modify_vendor1_item(self):
        r = requests.patch(f"{API}/vendor/catalog/{state['v1_item_id']}",
                           headers=_bearer(state["v2_token"]), json={
                               "name": "HIJACKED",
                               "tile_size": "x", "finish": "x", "batch_number": "x",
                               "shade_code": "x", "grade": "x",
                           })
        assert r.status_code == 404  # tenant-scoped filter -> not found

        r2 = requests.delete(f"{API}/vendor/catalog/{state['v1_item_id']}",
                             headers=_bearer(state["v2_token"]))
        assert r2.status_code == 404


# =========================================================================
# Buyer registration + RFQ → bid → award → order → milestone
# =========================================================================
class TestBuyerAndRFQFlow:
    def test_buyer_register_and_blocked(self):
        email = f"TEST_buyer_{SUFFIX}@example.com"
        r = requests.post(f"{API}/auth/register", json={
            "email": email,
            "password": "Test@123",
            "full_name": "Buyer One",
            "role": "BUYER",
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["user"]["account_status"] == "PENDING_APPROVAL"
        assert data["user"]["tenant_id"] is None
        state["buyer_token"] = data["token"]
        state["buyer_user_id"] = data["user"]["id"]

        # Cannot create RFQ while pending
        r2 = requests.post(f"{API}/rfq", headers=_bearer(state["buyer_token"]), json={
            "title": "Should fail", "tile_size": "600x600mm", "finish": "Glossy",
            "quantity_boxes": 10,
        })
        assert r2.status_code == 403
        assert "Pending Super Admin Approval" in r2.json()["detail"]

    def test_approve_buyer_user(self):
        r = requests.post(
            f"{API}/admin/users/{state['buyer_user_id']}/action",
            headers=_bearer(state["admin_token"]),
            json={"action": "APPROVE"},
        )
        assert r.status_code == 200
        assert r.json()["new_status"] == "APPROVED"

    def test_buyer_create_rfq(self):
        r = requests.post(f"{API}/rfq", headers=_bearer(state["buyer_token"]), json={
            "title": "Bulk order ivory tiles",
            "tile_size": "600x600mm",
            "finish": "Glossy",
            "quantity_boxes": 100,
            "target_price": 23.0,
            "notes": "Need by Q2",
        })
        assert r.status_code == 200, r.text
        rfq = r.json()
        assert rfq["status"] == "OPEN"
        assert rfq["buyer_id"] == state["buyer_user_id"]
        assert rfq["quantity_boxes"] == 100
        state["rfq_id"] = rfq["id"]

    def test_vendor_sees_open_rfq(self):
        r = requests.get(f"{API}/rfq", headers=_bearer(state["v1_token"]))
        assert r.status_code == 200
        ids = [x["id"] for x in r.json()]
        assert state["rfq_id"] in ids

    def test_vendor_places_bid(self):
        r = requests.post(f"{API}/rfq/{state['rfq_id']}/bid",
                          headers=_bearer(state["v1_token"]),
                          json={"price_per_box": 22.5, "delivery_days": 14, "notes": "FOB"})
        assert r.status_code == 200, r.text
        bid = r.json()
        assert bid["price_per_box"] == 22.5
        state["bid_id"] = bid["id"]

        # Also a competing bid from vendor2
        r2 = requests.post(f"{API}/rfq/{state['rfq_id']}/bid",
                           headers=_bearer(state["v2_token"]),
                           json={"price_per_box": 21.9, "delivery_days": 20})
        assert r2.status_code == 200
        state["bid_id_v2"] = r2.json()["id"]

    def test_buyer_awards_bid(self):
        r = requests.post(
            f"{API}/rfq/{state['rfq_id']}/award/{state['bid_id']}",
            headers=_bearer(state["buyer_token"]),
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["rfq"]["status"] == "AWARDED"
        order = data["order"]
        assert order["current_stage"] == "RAW_MATERIAL"
        assert order["price_per_box"] == 22.5
        assert order["total_price"] == 22.5 * 100
        state["order_id"] = order["id"]

    def test_vendor_advances_milestones(self):
        for stage in ["KILN_FIRING", "QA", "DISPATCHED"]:
            r = requests.post(
                f"{API}/orders/{state['order_id']}/milestone",
                headers=_bearer(state["v1_token"]),
                json={"stage": stage, "note": f"At {stage}"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["current_stage"] == stage

        # Final state: DISPATCHED active, prior stages done
        r2 = requests.get(f"{API}/orders", headers=_bearer(state["v1_token"]))
        order = next((o for o in r2.json() if o["id"] == state["order_id"]), None)
        assert order is not None
        stages = {m["stage"]: m["status"] for m in order["milestones"]}
        assert stages["RAW_MATERIAL"] == "DONE"
        assert stages["KILN_FIRING"] == "DONE"
        assert stages["QA"] == "DONE"
        assert stages["DISPATCHED"] == "ACTIVE"

    def test_vendor2_cannot_advance_vendor1_order(self):
        r = requests.post(
            f"{API}/orders/{state['order_id']}/milestone",
            headers=_bearer(state["v2_token"]),
            json={"stage": "QA"},
        )
        assert r.status_code == 404  # filtered by tenant_id

    def test_buyer_orders_isolated(self):
        r = requests.get(f"{API}/orders", headers=_bearer(state["buyer_token"]))
        assert r.status_code == 200
        ids = [o["id"] for o in r.json()]
        assert state["order_id"] in ids


# =========================================================================
# Suspend user blocks access
# =========================================================================
class TestSuspendUser:
    def test_suspend_buyer_blocks_access(self):
        # suspend the buyer
        r = requests.post(
            f"{API}/admin/users/{state['buyer_user_id']}/action",
            headers=_bearer(state["admin_token"]),
            json={"action": "SUSPEND"},
        )
        assert r.status_code == 200
        assert r.json()["new_status"] == "SUSPENDED"

        # buyer can no longer call protected endpoints
        r2 = requests.get(f"{API}/orders", headers=_bearer(state["buyer_token"]))
        assert r2.status_code == 403

    def test_cannot_modify_super_admin(self):
        # find super admin id
        r = requests.get(f"{API}/admin/users", headers=_bearer(state["admin_token"]))
        admin = next((u for u in r.json() if u["role"] == "SUPER_ADMIN"), None)
        assert admin
        r2 = requests.post(
            f"{API}/admin/users/{admin['id']}/action",
            headers=_bearer(state["admin_token"]),
            json={"action": "SUSPEND"},
        )
        assert r2.status_code == 400


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
