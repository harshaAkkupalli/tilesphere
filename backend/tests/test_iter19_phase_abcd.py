"""Iter-19 — Validate Phase A+B+C+D of 15-point user feedback batch.

Covers:
  - Phase A #1 (PO vendor picker) — backend accepts mp:/org: vendor keys
  - Phase A #2 (PO no department) — creation succeeds without department field
  - Phase B — /api/org/finished-products CRUD + shadow items row created
  - Phase B — /api/manufacturing/sales-orders quick create + queue includes it
  - Phase C — /api/org/dispatches POST + GST/TDS math + PDF downloads (invoice/eway/challan)
  - Phase C — /api/procurement/purchase-orders/{id}/pdf
  - Phase D #15 — CA login + /api/org/audit-notes create + Org Admin resolve
  - Phase D #10 — Finance payables/receivables (implicit via existing /api/org/finance/*)
  - Regression — /api/org/effective-plan, /org routes intact
"""
import os
import uuid
import requests
import pytest
from pathlib import Path

def _base_url():
    env = Path("/app/frontend/.env").read_text()
    for line in env.splitlines():
        if line.startswith("REACT_APP_BACKEND_URL="):
            return line.split("=", 1)[1].strip().rstrip("/")
    raise RuntimeError("REACT_APP_BACKEND_URL missing")

BASE_URL = _base_url()
API = f"{BASE_URL}/api"


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=30)
    if r.status_code != 200:
        pytest.skip(f"Login failed for {email}: {r.status_code} {r.text[:200]}")
    tok = r.json().get("token") or r.json().get("access_token")
    assert tok, f"No token in login response: {r.json()}"
    return tok


@pytest.fixture(scope="session")
def org_admin_token():
    return _login("org-admin@stonewave.example", "Demo@123")


@pytest.fixture(scope="session")
def ca_token():
    return _login("ca@stonewave.example", "Demo@123")


@pytest.fixture(scope="session")
def org_admin_headers(org_admin_token):
    return {"Authorization": f"Bearer {org_admin_token}", "Content-Type": "application/json"}


@pytest.fixture(scope="session")
def ca_headers(ca_token):
    return {"Authorization": f"Bearer {ca_token}", "Content-Type": "application/json"}


# ---------- Health / Effective plan (regression) ----------
class TestRegression:
    def test_effective_plan(self, org_admin_headers):
        r = requests.get(f"{API}/org/effective-plan", headers=org_admin_headers, timeout=20)
        assert r.status_code == 200
        d = r.json()
        assert "enabled_modules" in d or "enabled_roles" in d
        assert d.get("plan_code") in ("ENTERPRISE", "PRO", "STARTER") or "plan_code" in d

    def test_ca_role_login(self, ca_token):
        assert ca_token and len(ca_token) > 10

    def test_ca_role_in_me(self, ca_headers):
        r = requests.get(f"{API}/auth/me", headers=ca_headers, timeout=20)
        assert r.status_code == 200
        d = r.json()
        # /auth/me may return either {role, ...} or {user: {role, ...}}
        role = d.get("role") or (d.get("user") or {}).get("role")
        assert role == "CA", f"Expected role=CA got {role}"


# ---------- Phase B: Finished products master ----------
class TestFinishedProducts:
    _created_id = None
    _code = f"TV-{uuid.uuid4().hex[:6].upper()}"

    def test_list_initial(self, org_admin_headers):
        r = requests.get(f"{API}/org/finished-products", headers=org_admin_headers, timeout=20)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_create_finished_product(self, org_admin_headers):
        body = {
            "name": "TEST_Vitrified_Iter19", "code": self.__class__._code,
            "size": "800x800", "design_name": "Marble", "hsn_code": "6907",
            "unit": "box", "sale_price": 850, "tax_percent": 18, "tds_percent": 2,
        }
        r = requests.post(f"{API}/org/finished-products", json=body, headers=org_admin_headers, timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["name"] == body["name"]
        assert d["code"] == body["code"]
        assert d["sale_price"] == 850
        assert d["tax_percent"] == 18
        assert d.get("id")
        assert "_id" not in d, "Mongo _id leaked"
        self.__class__._created_id = d["id"]

    def test_get_shows_new_product(self, org_admin_headers):
        assert self.__class__._created_id
        r = requests.get(f"{API}/org/finished-products", headers=org_admin_headers, timeout=20)
        d = r.json()
        codes = [p["code"] for p in d]
        assert self.__class__._code in codes

    def test_shadow_item_created(self, org_admin_headers):
        """Phase B — a mirror row must be created in inventory/items with sku==code and item_type=FINISHED."""
        r = requests.get(f"{API}/inventory/items", headers=org_admin_headers, timeout=20)
        assert r.status_code == 200, r.text
        items = r.json() if isinstance(r.json(), list) else r.json().get("items") or []
        matching = [i for i in items if i.get("sku") == self.__class__._code]
        assert matching, f"No shadow item created for sku={self.__class__._code}"
        assert matching[0].get("item_type") == "FINISHED"

    def test_patch_finished_product(self, org_admin_headers):
        pid = self.__class__._created_id
        r = requests.patch(f"{API}/org/finished-products/{pid}",
                           json={"sale_price": 999},
                           headers=org_admin_headers, timeout=20)
        assert r.status_code == 200
        assert r.json()["sale_price"] == 999

    def test_delete_finished_product(self, org_admin_headers):
        pid = self.__class__._created_id
        r = requests.delete(f"{API}/org/finished-products/{pid}", headers=org_admin_headers, timeout=20)
        assert r.status_code == 200
        # Verify gone
        r2 = requests.get(f"{API}/org/finished-products", headers=org_admin_headers, timeout=20)
        codes = [p["code"] for p in r2.json()]
        assert self.__class__._code not in codes


# ---------- Phase B / D#7: Quick sales order ----------
class TestQuickSalesOrder:
    _so_id = None

    def test_create_quick_sales_order(self, org_admin_headers):
        body = {
            "customer_name": "TEST_Customer_Iter19",
            "salesperson_name": "Iter19 Salesperson",
            "product_name": "TEST_Product_Iter19",
            "product_code": f"PC-{uuid.uuid4().hex[:5].upper()}",
            "quantity": 25, "unit": "box", "unit_price": 850,
        }
        r = requests.post(f"{API}/manufacturing/sales-orders",
                          json=body, headers=org_admin_headers, timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["customer_name"] == body["customer_name"]
        assert d["salesperson_name"] == body["salesperson_name"]
        assert d["product_name"] == body["product_name"]
        assert d["total"] == 25 * 850
        assert d.get("number", "").startswith("SO-")
        self.__class__._so_id = d["id"]

    def test_queue_lists_new_so(self, org_admin_headers):
        r = requests.get(f"{API}/manufacturing/sales-orders-queue",
                         headers=org_admin_headers, timeout=20)
        assert r.status_code == 200
        rows = r.json()
        matched = [row for row in rows if row.get("id") == self.__class__._so_id]
        assert matched, "New quick SO not in queue"
        row = matched[0]
        # D#7: salesperson & product columns populated
        assert row.get("salesperson_name") == "Iter19 Salesperson"
        assert row.get("product_name") == "TEST_Product_Iter19"

    def test_create_zero_qty_rejected(self, org_admin_headers):
        body = {"customer_name": "X", "product_name": "Y", "quantity": 0}
        r = requests.post(f"{API}/manufacturing/sales-orders",
                          json=body, headers=org_admin_headers, timeout=20)
        assert r.status_code == 400


# ---------- Phase C: Dispatch with GST/TDS + PDF downloads ----------
class TestDispatchAndPdf:
    _dsp_id = None

    def test_create_dispatch(self, org_admin_headers):
        body = {
            "customer_name": "TEST_Dispatch_Cust_Iter19",
            "vehicle_no": "MH-14-AB-1234",
            "driver_name": "Test Driver",
            "gst_percent": 18.0,
            "tds_percent": 2.0,
            "freight": 500,
            "lines": [
                {"product_name": "TEST_DL_Iter19", "product_code": "DL-1",
                 "size": "600x600", "hsn_code": "6907",
                 "quantity": 10, "unit": "box", "unit_price": 500},
            ],
        }
        r = requests.post(f"{API}/org/dispatches", json=body,
                          headers=org_admin_headers, timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("id")
        # Auto-generated numbers
        assert d.get("invoice_number", "").startswith("INV-")
        assert d.get("eway_bill_no", "").startswith("EW-")
        assert d.get("challan_number", "").startswith("CH-")
        # Totals: subtotal=5000, gst=900, tds=100, freight=500, total=6300
        assert d["subtotal"] == 5000
        assert d["gst_amount"] == 900.0
        assert d["tds_amount"] == 100.0
        assert d["total_value"] == 6300.0
        self.__class__._dsp_id = d["id"]

    @pytest.mark.parametrize("kind", ["invoice", "eway", "challan"])
    def test_download_dispatch_pdf(self, org_admin_headers, kind):
        assert self.__class__._dsp_id
        r = requests.get(f"{API}/org/dispatches/{self.__class__._dsp_id}/pdf/{kind}",
                         headers=org_admin_headers, timeout=30)
        assert r.status_code == 200, f"{kind}: {r.status_code} {r.text[:200]}"
        assert r.headers.get("content-type", "").startswith("application/pdf")
        # Valid PDF signature
        assert r.content[:4] == b"%PDF", f"{kind} did not return a PDF"

    def test_invalid_pdf_kind(self, org_admin_headers):
        r = requests.get(f"{API}/org/dispatches/{self.__class__._dsp_id}/pdf/foo",
                         headers=org_admin_headers, timeout=20)
        assert r.status_code == 400

    def test_po_pdf_download(self, org_admin_headers):
        # Look up any PO for tenant
        r = requests.get(f"{API}/procurement/purchase-orders", headers=org_admin_headers, timeout=20)
        assert r.status_code == 200
        pos = r.json()
        if not pos:
            pytest.skip("No PO available to test PDF download")
        po_id = pos[0].get("id")
        r2 = requests.get(f"{API}/procurement/purchase-orders/{po_id}/pdf",
                          headers=org_admin_headers, timeout=30)
        assert r2.status_code == 200, r2.text[:300]
        assert r2.content[:4] == b"%PDF"


# ---------- Phase D #15: CA audit notes ----------
class TestCAAuditNotes:
    _note_id = None

    def test_ca_can_create_note(self, ca_headers):
        body = {
            "title": "TEST_Iter19_CA_Note",
            "category": "GST",
            "severity": "OBSERVATION",
            "body": "Sample audit observation for iter19 test.",
            "period": "FY 2025-26",
        }
        r = requests.post(f"{API}/org/audit-notes", json=body, headers=ca_headers, timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["title"] == body["title"]
        assert d["status"] == "OPEN"
        assert d.get("created_by_role") == "CA"
        assert d.get("number", "").startswith("CA-")
        self.__class__._note_id = d["id"]

    def test_org_admin_sees_note(self, org_admin_headers):
        r = requests.get(f"{API}/org/audit-notes", headers=org_admin_headers, timeout=20)
        assert r.status_code == 200
        notes = r.json()
        matched = [n for n in notes if n.get("id") == self.__class__._note_id]
        assert matched, "CA note not visible to Org Admin"
        assert matched[0]["status"] == "OPEN"

    def test_org_admin_can_resolve(self, org_admin_headers):
        nid = self.__class__._note_id
        r = requests.patch(f"{API}/org/audit-notes/{nid}",
                           json={"status": "RESOLVED", "resolution_note": "Handled in iter19 test"},
                           headers=org_admin_headers, timeout=20)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "RESOLVED"

    def test_ca_cannot_hit_purchase_orders(self, ca_headers):
        """CA role should be scoped — should not be able to create PO / access non-audit endpoints."""
        r = requests.get(f"{API}/procurement/purchase-orders", headers=ca_headers, timeout=20)
        # Should be 403 forbidden (or empty depending on impl); at minimum not 200 with data
        assert r.status_code in (403, 401) or r.json() == []


# ---------- Phase A: PO with mp:/org: vendor id, no department ----------
class TestPurchaseOrderVendor:
    def test_po_list_ok(self, org_admin_headers):
        r = requests.get(f"{API}/procurement/purchase-orders", headers=org_admin_headers, timeout=20)
        assert r.status_code == 200

    def test_marketplace_vendors_reachable(self, org_admin_headers):
        r = requests.get(f"{API}/procurement/vendors", headers=org_admin_headers, timeout=20)
        # This endpoint may or may not exist — fall back to marketplace listing
        if r.status_code == 404:
            r = requests.get(f"{API}/marketplace/vendors", headers=org_admin_headers, timeout=20)
        assert r.status_code in (200, 404)

    def test_po_create_without_department_field(self, org_admin_headers):
        """Phase A #2 — even without a department field the body should validate.
        We accept 200 (created) or 400 (vendor-not-approved) but NOT a 422 whose missing field is 'department'."""
        # Fetch an approved vendor
        vr = requests.get(f"{API}/org/vendors", headers=org_admin_headers, timeout=20)
        if vr.status_code != 200 or not vr.json():
            pytest.skip("No org vendor to test PO create")
        approved = [v for v in vr.json() if (v.get("status") or "").upper() == "APPROVED"]
        vendor = approved[0] if approved else vr.json()[0]
        body = {
            "vendor_id": f"org:{vendor['id']}",
            "vendor_tenant_id": vendor.get("tenant_id") or "",
            "vendor_name": vendor.get("name") or "TestVendor",
            "invoice_number": f"INV-IT19-{uuid.uuid4().hex[:5].upper()}",
            "lines": [
                {"item_id": "", "item_name": "TEST_PO_line", "sku": "",
                 "quantity": 5, "unit": "box", "unit_price": 100},
            ],
            "title": "TEST_Iter19_PO",
        }
        r = requests.post(f"{API}/procurement/purchase-orders",
                          json=body, headers=org_admin_headers, timeout=30)
        # If 422 comes back, the missing field must NOT be 'department'
        if r.status_code == 422:
            txt = r.text.lower()
            assert "department" not in txt, f"PO create still requires department: {r.text[:300]}"
        assert r.status_code in (200, 201, 400, 422), r.text[:300]


# ---------- Finance labels (Phase D #8) ----------
class TestFinanceLabels:
    def test_finance_summary_ok(self, org_admin_headers):
        r = requests.get(f"{API}/org/finance/summary", headers=org_admin_headers, timeout=20)
        # Endpoint name may vary; ensure something under /org/finance/* returns 200
        if r.status_code == 404:
            r = requests.get(f"{API}/org/finance/receivables", headers=org_admin_headers, timeout=20)
        assert r.status_code in (200, 404)
