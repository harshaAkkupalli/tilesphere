"""
iter-50 backend tests for TileSphere:
  1) Vendor manual PO with product line items (regression)
  2) Bulk customers upload — VENDOR_ADMIN and DISTRIBUTOR
  3) /finance/payments RBAC — DISTRIBUTOR now allowed (was 403)
  4) Vendor Customers/Distributor Customers/BI/Pricing/Plants regression endpoints
"""
import os
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL")
if not BASE_URL:
    # Fallback: read from frontend/.env (Emergent-managed public URL)
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip()
                break
BASE_URL = BASE_URL.rstrip("/")

VENDOR_EMAIL = "demo-vendor@ceranexus.com"
VENDOR_PASSWORD = "Demo@123"
DISTRIBUTOR_EMAIL = "distributor@stonewave.example"
DISTRIBUTOR_PASSWORD = "Demo@123"


def _login(email, password):
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": email, "password": password},
                      timeout=30)
    assert r.status_code == 200, f"login {email} failed: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def vendor_token():
    return _login(VENDOR_EMAIL, VENDOR_PASSWORD)


@pytest.fixture(scope="module")
def distributor_token():
    return _login(DISTRIBUTOR_EMAIL, DISTRIBUTOR_PASSWORD)


@pytest.fixture
def vendor_h(vendor_token):
    return {"Authorization": f"Bearer {vendor_token}"}


@pytest.fixture
def dist_h(distributor_token):
    return {"Authorization": f"Bearer {distributor_token}"}


# ------------------------------ Feature 1: Vendor manual PO with lines ---------
class TestVendorManualPOLines:
    def test_create_vendor_po_with_lines(self, vendor_h):
        payload = {
            "buyer_name": "TEST iter50 Buyer",
            "title": "iter50 PO with lines",
            "total": 15000,
            "currency": "INR",
            "lines": [
                {"product_id": None, "product_name": "TEST 600x600 Ivory Glossy", "quantity": 10, "rate": 1000, "amount": 10000},
                {"product_id": None, "product_name": "TEST 300x300 Wood Matt", "quantity": 5, "rate": 1000, "amount": 5000},
            ],
        }
        r = requests.post(f"{BASE_URL}/api/vendor/purchase-orders", json=payload, headers=vendor_h, timeout=30)
        assert r.status_code in (200, 201), r.text
        data = r.json()
        assert data["manual"] is True
        assert data["status"] == "APPROVED"
        assert data["total"] == 15000
        assert len(data.get("lines") or []) == 2
        assert data["lines"][0]["product_name"].startswith("TEST 600x600")

    def test_list_shows_created_po(self, vendor_h):
        r = requests.get(f"{BASE_URL}/api/procurement/purchase-orders", headers=vendor_h, timeout=30)
        assert r.status_code == 200
        items = r.json()
        assert any(i.get("title") == "iter50 PO with lines" for i in items)


# ------------------------------ Feature 2: Bulk customers ----------------------
def _mk_bulk_row(prefix, i, kind="customer", email=None):
    return {
        "name": f"TEST_{prefix}_Customer_{i}_{uuid.uuid4().hex[:6]}",
        "kind": kind,
        "phone": f"+91-99999{i:05d}",
        "email": email if email is not None else f"test_{prefix}_{uuid.uuid4().hex[:8]}@example.com",
        "gst": "",
        "address": "TEST address",
        "region": "Gujarat",
        "credit_limit": "100000",
        "credit_terms": "NET 30",
        "notes": "iter50 seed",
    }


class TestBulkCustomers:
    def test_template_csv(self, vendor_h):
        r = requests.get(f"{BASE_URL}/api/sales/customers/template", headers=vendor_h, timeout=30)
        assert r.status_code == 200
        assert "name,kind" in r.text
        assert "credit_limit" in r.text

    def test_bulk_upload_vendor_admin(self, vendor_h):
        rows = [_mk_bulk_row("vendor", 1), _mk_bulk_row("vendor", 2, kind="builder"),
                {"name": "", "email": "noname@example.com"}]  # errors row
        r = requests.post(f"{BASE_URL}/api/sales/customers/bulk", json={"customers": rows}, headers=vendor_h, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["created"] == 2
        assert data["total"] == 3
        assert len(data["errors"]) == 1
        assert "name required" in data["errors"][0]["error"].lower()

    def test_bulk_upload_dedupes_on_reupload(self, vendor_h):
        email = f"test_dedup_{uuid.uuid4().hex[:6]}@example.com"
        row = _mk_bulk_row("dedup", 1, email=email)
        # First upload: created 1
        r1 = requests.post(f"{BASE_URL}/api/sales/customers/bulk", json={"customers": [row]}, headers=vendor_h, timeout=30)
        assert r1.status_code == 200
        assert r1.json()["created"] == 1
        # Re-upload same email: skipped as existing
        r2 = requests.post(f"{BASE_URL}/api/sales/customers/bulk", json={"customers": [row]}, headers=vendor_h, timeout=30)
        assert r2.status_code == 200
        data = r2.json()
        assert data["created"] == 0
        assert data["skipped_existing"] == 1

    def test_bulk_upload_normalizes_kind_and_coerces_credit_limit(self, vendor_h):
        rows = [_mk_bulk_row("norm", 1, kind="architect"),
                {**_mk_bulk_row("norm", 2), "credit_limit": "not-a-number"}]
        r = requests.post(f"{BASE_URL}/api/sales/customers/bulk", json={"customers": rows}, headers=vendor_h, timeout=30)
        assert r.status_code == 200
        assert r.json()["created"] == 2
        # Verify via list
        lst = requests.get(f"{BASE_URL}/api/sales/customers", headers=vendor_h, timeout=30).json()
        norm_cust = next((c for c in lst if c.get("name", "").startswith("TEST_norm_Customer_1")), None)
        assert norm_cust is not None
        assert norm_cust["kind"] == "ARCHITECT"

    def test_bulk_upload_distributor(self, dist_h):
        rows = [_mk_bulk_row("dist", 1)]
        r = requests.post(f"{BASE_URL}/api/sales/customers/bulk", json={"customers": rows}, headers=dist_h, timeout=30)
        assert r.status_code == 200, r.text
        assert r.json()["created"] == 1


# ------------------------------ Feature 3: Distributor payments RBAC -----------
class TestPaymentsRBAC:
    def test_distributor_can_record_payment(self, dist_h):
        body = {
            "customer_name": "TEST iter50 Dist Payer",
            "customer_email": f"test_dist_pay_{uuid.uuid4().hex[:6]}@example.com",
            "method": "NEFT",
            "amount": 1234.56,
            "reference": "TEST-UTR-iter50",
            "notes": "iter50 distributor payment RBAC test",
            "allocations": [],
        }
        r = requests.post(f"{BASE_URL}/api/finance/payments", json=body, headers=dist_h, timeout=30)
        assert r.status_code == 200, f"expected 200, got {r.status_code}: {r.text}"
        data = r.json()
        assert data["number"].startswith("PMT-")
        assert data["amount"] == 1234.56
        assert data["customer_name"] == "TEST iter50 Dist Payer"

    def test_distributor_payment_appears_in_list(self, dist_h):
        r = requests.get(f"{BASE_URL}/api/finance/payments", headers=dist_h, timeout=30)
        assert r.status_code == 200
        pmts = r.json()
        assert any(p.get("customer_name") == "TEST iter50 Dist Payer" for p in pmts)

    def test_vendor_admin_can_record_payment(self, vendor_h):
        body = {
            "customer_name": "TEST iter50 Vendor Payer",
            "customer_email": f"test_vend_pay_{uuid.uuid4().hex[:6]}@example.com",
            "method": "IMPS",
            "amount": 500,
            "reference": None,
            "notes": None,
            "allocations": [],
        }
        r = requests.post(f"{BASE_URL}/api/finance/payments", json=body, headers=vendor_h, timeout=30)
        assert r.status_code == 200, r.text
        assert r.json()["number"].startswith("PMT-")


# ------------------------------ Feature 4: Regression endpoints ---------------
class TestRegressions:
    @pytest.mark.parametrize("path", [
        "/api/sales/customers",
        "/api/vendor/bi/kpis",
        "/api/vendor/pricing/tiers",
        "/api/vendor/pricing/dealers",
    ])
    def test_vendor_endpoints_ok(self, vendor_h, path):
        r = requests.get(f"{BASE_URL}{path}", headers=vendor_h, timeout=30)
        # 200 or 404 not-found route is acceptable info; 403 would be a regression
        assert r.status_code != 403, f"{path} returned 403 for vendor: {r.text}"
        assert r.status_code < 500, f"{path} returned {r.status_code}: {r.text[:200]}"

    @pytest.mark.parametrize("path", [
        "/api/sales/customers",
        "/api/finance/payments",
        "/api/distributor/kpis",
        "/api/org/dispatches",
    ])
    def test_distributor_endpoints_ok(self, dist_h, path):
        r = requests.get(f"{BASE_URL}{path}", headers=dist_h, timeout=30)
        assert r.status_code != 403, f"{path} returned 403 for distributor: {r.text}"
        assert r.status_code < 500, f"{path} returned {r.status_code}: {r.text[:200]}"

    def test_vendor_catalog_endpoint(self, vendor_h):
        r = requests.get(f"{BASE_URL}/api/vendor/catalog", headers=vendor_h, timeout=30)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_org_finished_products_endpoint(self, vendor_h):
        r = requests.get(f"{BASE_URL}/api/org/finished-products", headers=vendor_h, timeout=30)
        # Vendor tenant may or may not have finished products, but endpoint must not 403/500
        assert r.status_code in (200, 404)


# ------------------------------ Cleanup ---------------------------------------
@pytest.fixture(scope="module", autouse=True)
def cleanup_test_data():
    yield
    # Best-effort cleanup via API delete endpoints — the module intentionally
    # doesn't reach into Mongo directly to keep tests loosely coupled.
    try:
        token = _login(VENDOR_EMAIL, VENDOR_PASSWORD)
        h = {"Authorization": f"Bearer {token}"}
        lst = requests.get(f"{BASE_URL}/api/sales/customers", headers=h, timeout=30).json()
        for c in lst:
            if (c.get("name") or "").startswith("TEST_"):
                requests.delete(f"{BASE_URL}/api/sales/customers/{c['id']}", headers=h, timeout=10)
    except Exception:
        pass
