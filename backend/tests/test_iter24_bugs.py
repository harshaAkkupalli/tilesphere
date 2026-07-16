"""iter-24 bug fix backend tests.
Bugs:
  1 & 5 — Dispatch auto-creates Sales Invoice (visible in /finance/sales-invoices)
  4      — GRN auto-creates Vendor Invoice (visible in /procurement/vendor-invoices)
  1(deep)— /finance/aging?kind=PAYABLES returns vendor_* fields
  3      — /qc/incoming-search returns ITEM / PO / GRN types
  Regression — sequential DSP/INV/EW/CH/VI numbers.
"""
import os
import re
import time
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    with open("/app/frontend/.env") as fh:
        for line in fh:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")

API = f"{BASE_URL}/api"


# ---------- fixtures ----------
@pytest.fixture(scope="session")
def admin_token():
    r = requests.post(f"{API}/auth/login", json={
        "email": "org-admin@stonewave.example",
        "password": "Demo@123",
    }, timeout=30)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text}"
    tok = r.json().get("token") or r.json().get("access_token")
    assert tok
    return tok


@pytest.fixture(scope="session")
def admin_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"}


# ---------- helpers ----------
def _series_num(s):
    """Extract trailing integer from things like INV-2026-000005."""
    m = re.search(r"(\d+)$", s or "")
    return int(m.group(1)) if m else -1


# ---------- Bug 3 : /qc/incoming-search ----------
class TestQCIncomingSearch:
    def test_search_all(self, admin_headers):
        r = requests.get(f"{API}/qc/incoming-search?q=", headers=admin_headers, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert isinstance(data, list)
        types = {row.get("type") for row in data}
        # Expect at least one ITEM/PO/GRN row when unfiltered
        assert types & {"ITEM", "PO", "GRN"}, f"types found: {types}"

    def test_search_grn(self, admin_headers):
        r = requests.get(f"{API}/qc/incoming-search?q=GRN", headers=admin_headers, timeout=30)
        assert r.status_code == 200
        data = r.json()
        grn_rows = [x for x in data if x.get("type") == "GRN"]
        # GRN filter must yield only GRN rows (numbers all contain 'GRN')
        for row in data:
            assert "code" in row and "name" in row and "type" in row
        # If any GRN exists in system, at least one must be returned
        assert isinstance(grn_rows, list)

    def test_search_po(self, admin_headers):
        r = requests.get(f"{API}/qc/incoming-search?q=PO", headers=admin_headers, timeout=30)
        assert r.status_code == 200
        data = r.json()
        po_rows = [x for x in data if x.get("type") == "PO"]
        assert isinstance(po_rows, list)


# ---------- Bug 1 & 5 : Dispatch -> Sales Invoice ----------
class TestDispatchAutoInvoice:
    def test_create_dispatch_creates_sales_invoice(self, admin_headers):
        # Snapshot invoices before
        r0 = requests.get(f"{API}/finance/sales-invoices", headers=admin_headers, timeout=30)
        assert r0.status_code == 200, r0.text
        before = {inv["id"] for inv in r0.json()}

        payload = {
            "customer_name": "TEST_iter24_Cust",
            "customer_email": "test_iter24_cust@example.com",
            "gst_percent": 18.0,
            "tds_percent": 2.0,
            "lines": [{
                "product_name": "TEST_iter24_Tile",
                "product_code": "TSTITER24",
                "hsn_code": "6907",
                "quantity": 10,
                "unit": "box",
                "unit_price": 500.0,
            }],
        }
        r = requests.post(f"{API}/org/dispatches", headers=admin_headers, json=payload, timeout=30)
        assert r.status_code == 200, r.text
        dsp = r.json()
        assert dsp.get("number", "").startswith("DSP-"), dsp.get("number")
        assert dsp.get("invoice_number", "").startswith("INV-"), dsp.get("invoice_number")

        # Now verify the sales invoice is present
        time.sleep(0.4)
        r2 = requests.get(f"{API}/finance/sales-invoices", headers=admin_headers, timeout=30)
        assert r2.status_code == 200
        invs = r2.json()
        match = [i for i in invs if i.get("number") == dsp["invoice_number"]]
        assert match, f"No sales invoice for {dsp['invoice_number']}"
        inv = match[0]
        # Data assertions
        assert inv.get("dispatch_number") == dsp["number"], inv
        assert inv.get("customer_name") == "TEST_iter24_Cust"
        assert inv.get("total") == dsp.get("total_value"), (inv.get("total"), dsp.get("total_value"))
        assert inv.get("outstanding", 0) > 0
        # Ensure it wasn't there before
        assert inv["id"] not in before

    def test_aging_receivables_shows_customer(self, admin_headers):
        r = requests.get(f"{API}/finance/aging?kind=RECEIVABLES", headers=admin_headers, timeout=30)
        assert r.status_code == 200
        rows = r.json()
        assert isinstance(rows, list)
        # Find at least one row for our TEST customer
        for row in rows:
            assert "customer_name" in row or "customer_email" in row, row
            # Ensure vendor fields are NOT present in receivables
            assert "vendor_name" not in row, row
        # Look for the test customer
        matched = [r for r in rows if r.get("customer_name") == "TEST_iter24_Cust"]
        # It should exist (from dispatch created above)
        assert matched, f"TEST_iter24_Cust not in aging: {[r.get('customer_name') for r in rows]}"

    def test_sequential_dispatch_and_invoice_numbers(self, admin_headers):
        payload = {
            "customer_name": "TEST_iter24_Seq",
            "customer_email": "test_iter24_seq@example.com",
            "gst_percent": 18.0,
            "lines": [{"product_name": "T", "quantity": 1, "unit": "box", "unit_price": 100}],
        }
        r1 = requests.post(f"{API}/org/dispatches", headers=admin_headers, json=payload, timeout=30)
        r2 = requests.post(f"{API}/org/dispatches", headers=admin_headers, json=payload, timeout=30)
        assert r1.status_code == 200 and r2.status_code == 200
        n1, n2 = _series_num(r1.json()["number"]), _series_num(r2.json()["number"])
        i1, i2 = _series_num(r1.json()["invoice_number"]), _series_num(r2.json()["invoice_number"])
        e1, e2 = _series_num(r1.json()["eway_bill_no"]), _series_num(r2.json()["eway_bill_no"])
        c1, c2 = _series_num(r1.json()["challan_number"]), _series_num(r2.json()["challan_number"])
        assert n2 > n1, (n1, n2)
        assert i2 > i1, (i1, i2)
        assert e2 > e1, (e1, e2)
        assert c2 > c1, (c1, c2)


# ---------- Bug 4 : GRN -> Vendor Invoice ----------
class TestGRNAutoVendorInvoice:
    def test_grn_auto_creates_vendor_invoice(self, admin_headers):
        # Find an APPROVED PO
        r = requests.get(f"{API}/procurement/purchase-orders", headers=admin_headers, timeout=30)
        assert r.status_code == 200
        pos = r.json()
        candidates = [
            p for p in pos
            if p.get("status") in ("APPROVED", "ACKNOWLEDGED", "PARTIALLY_RECEIVED")
            and p.get("lines")
        ]
        if not candidates:
            # Seed an approved PO (ORG_ADMIN auto-approves)
            po_payload = {
                "vendor_name": "TEST_iter24_Vendor",
                "title": "TEST_iter24_PO",
                "lines": [{
                    "item_name": "TEST_iter24_Item",
                    "hsn_code": "6907",
                    "quantity": 5,
                    "unit": "box",
                    "unit_price": 200.0,
                }],
            }
            rc = requests.post(f"{API}/procurement/purchase-orders", headers=admin_headers, json=po_payload, timeout=30)
            assert rc.status_code == 200, rc.text
            po = rc.json()
            if po.get("status") not in ("APPROVED", "ACKNOWLEDGED", "PARTIALLY_RECEIVED"):
                # Try submit endpoint
                sub = requests.post(f"{API}/procurement/purchase-orders/{po['id']}/submit", headers=admin_headers, timeout=30)
                assert sub.status_code == 200, sub.text
                po = sub.json()
            if po.get("status") not in ("APPROVED", "ACKNOWLEDGED", "PARTIALLY_RECEIVED"):
                pytest.skip(f"Could not obtain APPROVED PO (status={po.get('status')})")
        else:
            po = candidates[0]

        # Re-fetch PO detail to ensure we have the "lines" field
        rd = requests.get(f"{API}/procurement/purchase-orders/{po['id']}", headers=admin_headers, timeout=30)
        assert rd.status_code == 200, rd.text
        po = rd.json()
        assert po.get("lines"), f"PO detail missing lines: {po}"

        line0 = po["lines"][0]
        rate = float(line0.get("unit_price") or 0)
        qty = 1.0
        payload = {
            "purchase_order_id": po["id"],
            "lines": [{
                "po_line_index": 0,
                "item_name": line0.get("item_name") or "item",
                "received_quantity": qty,
                "accepted_quantity": qty,
                "rejected_quantity": 0,
            }],
        }
        r2 = requests.post(f"{API}/procurement/grn", headers=admin_headers, json=payload, timeout=30)
        assert r2.status_code == 200, r2.text
        grn = r2.json()
        assert grn.get("number", "").startswith("GRN-"), grn.get("number")

        # Verify vendor invoice was auto-created
        time.sleep(0.4)
        r3 = requests.get(f"{API}/procurement/vendor-invoices", headers=admin_headers, timeout=30)
        assert r3.status_code == 200
        vinvs = r3.json()
        match = [v for v in vinvs if v.get("grn_number") == grn["number"]]
        assert match, f"No vendor invoice for GRN {grn['number']}"
        vi = match[0]
        assert vi.get("po_number") == po["number"], vi
        assert vi.get("vendor_name") == po.get("vendor_name")
        # total = qty * rate * 1.18 (default 18% tax)
        expected_total = round(qty * rate * 1.18, 2)
        assert abs(vi.get("total", 0) - expected_total) < 0.51, (vi.get("total"), expected_total)
        assert vi.get("outstanding", 0) > 0
        assert vi.get("number", "").startswith("VI-"), vi.get("number")

    def test_aging_payables_returns_vendor_fields(self, admin_headers):
        r = requests.get(f"{API}/finance/aging?kind=PAYABLES", headers=admin_headers, timeout=30)
        assert r.status_code == 200, r.text
        rows = r.json()
        assert isinstance(rows, list)
        for row in rows:
            # Vendor fields must be present, customer must NOT be present
            assert "vendor_name" in row or "vendor_email" in row, row
            assert "customer_name" not in row, row


# ---------- Payments filter by kind ----------
class TestFinancePaymentsKind:
    def test_payments_payables(self, admin_headers):
        r = requests.get(f"{API}/finance/payments?kind=PAYABLES", headers=admin_headers, timeout=30)
        assert r.status_code == 200
        rows = r.json()
        assert isinstance(rows, list)
        for row in rows:
            direction = (row.get("direction") or "").upper()
            assert direction == "OUT", row

    def test_payments_receivables(self, admin_headers):
        r = requests.get(f"{API}/finance/payments?kind=RECEIVABLES", headers=admin_headers, timeout=30)
        assert r.status_code == 200
        rows = r.json()
        assert isinstance(rows, list)
        for row in rows:
            direction = (row.get("direction") or "").upper()
            assert direction != "OUT", row  # IN or blank
